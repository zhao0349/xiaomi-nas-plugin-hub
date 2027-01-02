import type { ReactNode } from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { SegmentedControl } from '../../../frontend/src/components/SegmentedControl';
import { SrOnly } from '../../../frontend/src/components/SrOnly';
import { resolveRunRowActionState } from './runRecovery';
import { shouldAllowRunMessageExpand, type MiCloudRunStatusFilter } from './filters';
import { runStatusMeta } from './recoveryGuidance';
import {
  formatBytes,
  formatCompactTimestamp,
  formatIsoTimestamp,
  formatTimestamp,
  triggerLabel,
  type MiCloudRunRecord,
} from './types';
import type { MiCloudBackupWorkbenchController } from './useMiCloudBackupWorkbench';

interface RunsTabPanelProps {
  ctrl: MiCloudBackupWorkbenchController;
  renderAccountPicker: (scope: 'tasks' | 'runs') => ReactNode;
}

export function RunsTabPanel({ ctrl, renderAccountPicker }: RunsTabPanelProps) {
  const {
    accounts,
    recentRuns,
    accountById,
    taskById,
    accountFilterState,
    accountFilteredRuns,
    completedRunsCount,
    errorRunsCount,
    filteredRuns,
    runStatusFilter,
    setRunStatusFilter,
    runHistoryLimit,
    runHistoryLimitOptions,
    runLimitSaving,
    handleRunHistoryLimitChange,
    compactRuns,
    expandedRunIds,
    toggleRunExpanded,
    tasksSnapshotStale,
    setReloginAccount,
    setLoginModalOpen,
    setE2eeAccount,
    setVerifyTaskId,
    setVerifySourceRunId,
    setVerifySessionId,
    setVerifyActionSubmitted,
    verifySessionRef,
    verifyActionSubmittedRef,
    openFailedModal,
    locateTask,
    renderRebuildReport,
    reportModal,
  } = ctrl;

  const renderRunActions = (run: MiCloudRunRecord) => {
    const task = taskById.get(run.taskId);
    const acct = accountById.get(run.accountId);
    const actionState = resolveRunRowActionState(run, task, acct);
    if (!actionState.taskExists || !task) {
      if (tasksSnapshotStale) {
        return (
          <span className="mcb-run-deleted" data-testid={`mcb-run-stale-${run.runId}`}>
            任务信息待刷新
          </span>
        );
      }
      return (
        <span className="mcb-run-deleted" data-testid={`mcb-run-deleted-${run.runId}`}>
          任务已删除
        </span>
      );
    }
    const verifyDisabled = task.blockedCode === 'REBUILD_REVIEW_REQUIRED' || Boolean(task.rebuildPending);
    const verifyBtnId = `mcb-run-verify-btn-${run.runId}`;
    const failedBtnId = `mcb-run-failed-btn-${run.runId}`;
    const locateBtnId = `mcb-run-locate-btn-${run.runId}`;
    return (
      <div className="mcb-run-actions">
        {actionState.primaryAction === 'verify' ? (
          <button
            type="button"
            id={verifyBtnId}
            className="hg-btn hg-btn-sm hg-btn-primary"
            disabled={verifyDisabled}
            onClick={() => {
              const nextSessionId = verifySessionRef.current.sessionId + 1;
              verifySessionRef.current = { sessionId: nextSessionId, sourceRunId: run.runId };
              setVerifySessionId(nextSessionId);
              setVerifySourceRunId(run.runId);
              verifyActionSubmittedRef.current = false;
              setVerifyActionSubmitted(false);
              setVerifyTaskId(run.taskId);
            }}
            data-testid={verifyBtnId}
          >
            查看最近校验
          </button>
        ) : actionState.primaryAction === 'failed_items' ? (
          <button
            type="button"
            id={failedBtnId}
            className="hg-btn hg-btn-sm hg-btn-primary"
            onClick={() => openFailedModal(task.id, 'runs', failedBtnId, run.runId)}
            data-testid={failedBtnId}
          >
            查看当前失败项
          </button>
        ) : actionState.primaryAction === 'relogin' && acct ? (
          <button
            type="button"
            className="hg-btn hg-btn-sm hg-btn-primary"
            onClick={() => {
              setReloginAccount(acct);
              setLoginModalOpen(true);
            }}
            data-testid={`mcb-run-relogin-btn-${run.runId}`}
          >
            重新登录
          </button>
        ) : actionState.primaryAction === 'unlock_e2ee' && acct ? (
          <button
            type="button"
            className="hg-btn hg-btn-sm hg-btn-primary"
            onClick={() => setE2eeAccount(acct)}
            data-testid={`mcb-run-e2ee-btn-${run.runId}`}
          >
            解锁密钥
          </button>
        ) : null}
        <button
          type="button"
          id={locateBtnId}
          className="hg-btn hg-btn-sm"
          onClick={() => locateTask(task.id)}
          data-testid={locateBtnId}
        >
          定位任务
        </button>
      </div>
    );
  };

  return (
            <>
          <div className="mcb-filter-bar">
            <SegmentedControl
              options={[
                { id: 'all', label: '全部', count: accountFilteredRuns.length },
                { id: 'completed', label: '已完成', count: completedRunsCount },
                { id: 'error', label: '有错误', count: errorRunsCount },
              ]}
              value={runStatusFilter}
              onChange={(next) => setRunStatusFilter(next as MiCloudRunStatusFilter)}
              ariaLabel="按状态筛选运行记录"
            />
            <div className="mcb-filter-bar-right">
              <AdaptivePicker
                sheetTitle="运行记录保留条数"
                variant="dual-line"
                className="mcb-filter-picker mcb-runs-limit-picker"
                testId="mcb-runs-limit-picker"
                busy={runLimitSaving}
                ariaLabel={`运行记录保留条数：保留最近 ${runHistoryLimit} 条`}
                options={runHistoryLimitOptions}
                value={String(runHistoryLimit)}
                onChange={(next) => void handleRunHistoryLimitChange(next)}
                triggerLabel={
                  <span className="mcb-runs-limit-trigger-content hg-tabular-nums">
                    <span className="mcb-runs-limit-prefix">保留</span>
                    <span>{runHistoryLimit} 条</span>
                  </span>
                }
              />
              {renderAccountPicker('runs')}
            </div>
          </div>
          <div className={`mcb-card mcb-runs-card${filteredRuns.length > 0 ? ' has-items' : ''}`}>
            {filteredRuns.length === 0 ? (
              <div className="mcb-empty">
                <h2>{recentRuns.length === 0 ? '暂无运行记录' : '当前筛选条件下暂无运行记录'}</h2>
                <p>
                  {recentRuns.length === 0
                    ? '执行过备份任务后，这里会展示每次增量同步的结果、耗时和传输字节数。'
                    : '可切换上方状态或账号筛选条件查看全部运行记录。'}
                </p>
              </div>
            ) : !compactRuns ? (
                <div className="mcb-table-wrap mcb-runs-table-view">
                  <table className="mcb-table mcb-runs-table">
                    <caption className="hg-sr-only">备份运行记录</caption>
                    <thead>
                      <tr>
                        <th scope="col" className="mcb-runs-col-status">状态</th>
                        <th scope="col" className="mcb-runs-col-task">任务</th>
                        <th scope="col" className="mcb-runs-col-trigger">触发</th>
                        <th scope="col" className="mcb-runs-col-time">开始时间</th>
                        <th scope="col" className="mcb-runs-col-counts">新增 / 跳过 / 失败</th>
                        <th scope="col" className="mcb-runs-col-bytes">流量</th>
                        <th scope="col" className="mcb-runs-col-msg">说明</th>
                        <th scope="col" className="mcb-runs-col-actions">操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {filteredRuns.map((run) => {
                        const meta = runStatusMeta(run.status);
                        const runTask = taskById.get(run.taskId);
                        return (
                          <tr key={run.runId}>
                            <td className="mcb-runs-col-status">
                              <span className={`mcb-badge mcb-badge-${meta.tone}`}>{meta.label}</span>
                            </td>
                            <td className="mcb-runs-col-task">
                              {runTask ? (
                                <button
                                  type="button"
                                  className="mcb-link-btn"
                                  onClick={() => locateTask(runTask.id)}
                                  data-testid={`mcb-run-task-link-${run.runId}`}
                                >
                                  {run.taskName}
                                </button>
                              ) : (
                                run.taskName
                              )}
                            </td>
                            <td className="mcb-runs-col-trigger">{triggerLabel(run.triggerType)}</td>
                            <td className="mcb-runs-col-time hg-tabular-nums">{formatTimestamp(run.startedAt)}</td>
                            <td className="mcb-runs-col-counts hg-tabular-nums">
                              {run.downloadedCount} / {run.skippedCount} /{' '}
                              {run.failedCount > 0 ? (
                                <span className="mcb-run-count-fail">{run.failedCount}</span>
                              ) : (
                                run.failedCount
                              )}
                            </td>
                            <td className="mcb-runs-col-bytes hg-tabular-nums">{formatBytes(run.bytesTransferred)}</td>
                            <td className="mcb-runs-col-msg">{run.message}{renderRebuildReport(run)}</td>
                            <td className="mcb-runs-col-actions">{renderRunActions(run)}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
            ) : (
                <div className="mcb-runs-list-view" data-testid="mcb-runs-list-view">
                  {filteredRuns.map((run) => {
                    const meta = runStatusMeta(run.status);
                    const trimmedMsg = (run.message || '').trim();
                    const canExpandMsg = shouldAllowRunMessageExpand(trimmedMsg);
                    const isExpanded = Boolean(expandedRunIds[run.runId]);
                    const msgToneClass =
                      meta.tone === 'danger'
                        ? ' is-tone-danger'
                        : meta.tone === 'warning'
                          ? ' is-tone-warning'
                          : '';
                    const showAccountChip =
                      accounts.length > 1 && accountFilterState.effectiveAccountId === 'all';
                    const accountName = showAccountChip ? (accountById.get(run.accountId)?.nickname || '') : '';
                    const fullTime = formatTimestamp(run.startedAt);
                    const startedAtIso = formatIsoTimestamp(run.startedAt);
                    const compactTime = formatCompactTimestamp(run.startedAt);
                    const runTask = taskById.get(run.taskId);
                    return (
                      <article
                        key={run.runId}
                        className="mcb-run-item"
                        data-testid={`mcb-run-item-${run.runId}`}
                      >
                        <div className="mcb-run-item-head">
                          <div className="mcb-run-item-title-group">
                            {runTask ? (
                              <button
                                type="button"
                                className="mcb-link-btn mcb-run-item-title"
                                title={run.taskName}
                                onClick={() => locateTask(runTask.id)}
                                data-testid={`mcb-run-task-link-${run.runId}`}
                              >
                                {run.taskName}
                              </button>
                            ) : (
                              <span className="mcb-run-item-title" title={run.taskName}>
                                {run.taskName}
                              </span>
                            )}
                            <span className={`mcb-badge mcb-badge-${meta.tone}`}>{meta.label}</span>
                          </div>
                          {startedAtIso ? (
                            <time
                              className="mcb-run-item-time hg-tabular-nums"
                              dateTime={startedAtIso}
                              title={fullTime}
                            >
                              <SrOnly>开始时间 {fullTime}</SrOnly>
                              <span aria-hidden="true">{compactTime}</span>
                            </time>
                          ) : (
                            <span
                              className="mcb-run-item-time hg-tabular-nums"
                              title={fullTime}
                            >
                              <SrOnly>开始时间 {fullTime}</SrOnly>
                              <span aria-hidden="true">{compactTime}</span>
                            </span>
                          )}
                        </div>

                        <div className="mcb-run-item-metrics">
                          <span className="mcb-run-chip">{triggerLabel(run.triggerType)}</span>
                          {accountName ? (
                            <span className="mcb-run-chip mcb-run-chip-account" title={accountName}>
                              {accountName}
                            </span>
                          ) : null}
                          <span className="mcb-run-chip hg-tabular-nums">新增 {run.downloadedCount}</span>
                          <span className="mcb-run-chip hg-tabular-nums">跳过 {run.skippedCount}</span>
                          {run.failedCount > 0 ? (
                            <span className="mcb-run-chip mcb-run-chip-danger hg-tabular-nums">
                              失败 {run.failedCount}
                            </span>
                          ) : null}
                          <span className="mcb-run-chip hg-tabular-nums">{formatBytes(run.bytesTransferred)}</span>
                        </div>

                        {trimmedMsg.length > 0 ? (
                          canExpandMsg ? (
                            <button
                              type="button"
                              className={`mcb-run-item-msg-toggle${msgToneClass}`}
                              aria-expanded={isExpanded}
                              onClick={() => toggleRunExpanded(run.runId)}
                            >
                              <span
                                className={`mcb-run-item-msg${isExpanded ? ' is-expanded' : ' is-clamped'}`}
                              >
                                {trimmedMsg}
                              </span>
                              <span className="mcb-run-item-msg-action">
                                {isExpanded ? '收起' : '展开'}
                              </span>
                            </button>
                          ) : (
                            <p className={`mcb-run-item-msg${msgToneClass}`}>{trimmedMsg}</p>
                          )
                        ) : null}
                        {renderRebuildReport(run)}
                        <div className="mcb-run-item-actions">{renderRunActions(run)}</div>
                      </article>
                    );
                  })}
                </div>
            )}
          </div>
          {reportModal}
            </>
  );
}
