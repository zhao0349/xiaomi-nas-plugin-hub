import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { useToast } from '../components/NotificationCenterProvider';
import { ProgressBar } from '../components/ProgressBar';
import { ScrollableRegion } from '../components/ScrollableRegion';
import { SrOnly } from '../components/SrOnly';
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
import { AccountLoginModal, E2eeUnlockModal } from './micloudbackup/AccountModals';
import { BatchManageTasksModal } from './micloudbackup/BatchManageTasksModal';
import { mcbGet, mcbPost } from './micloudbackup/client';
import { useRebuildReport } from './micloudbackup/RebuildReportAction';
import { FailedItemsModal, restoreFailedModalFallbackFocus } from './micloudbackup/FailedItemsModal';
import { computeTaskOverlaps, formatOverlapLabelPreview } from './micloudbackup/overlap';
import {
  computeLocateTaskFilterUpdates,
  hasUnmatchedRunTaskIds,
  resolveRunRowActionState,
  resolveVerifyModalTriggerElementId,
  shouldMarkVerifySessionSubmitted,
  type VerifyModalSessionIdentity,
} from './micloudbackup/runRecovery';
import { TaskRunStatus } from './micloudbackup/TaskRunStatus';
import { TaskModal } from './micloudbackup/TaskModal';
import { computeLatestVerifyRunMarker, VerifyModal } from './micloudbackup/VerifyModal';
import {
  MICLOUD_RUN_HISTORY_LIMITS,
  applyMiCloudReadFailure,
  applyMiCloudReadSuccess,
  classifyRunStatusBucket,
  createEmptyMiCloudReadErrors,
  deriveAccountFilterState,
  deriveMiCloudToolbarState,
  dirPresetLabel,
  driveSyncModeLabel,
  filterRunsByAccount,
  filterRunsByStatus,
  filterTasksByAccount,
  formatBytes,
  formatCompactTimestamp,
  formatDriveScopeSummary,
  formatIsoTimestamp,
  formatRecorderCategoriesSummary,
  formatTimestamp,
  getActiveMiCloudReadError,
  isRealtimeSupportedTaskType,
  mediaFilterLabel,
  normalizeRunHistoryLimit,
  realtimeStatusMeta,
  resolveMiCloudRetryScope,
  runStatusMeta,
  scheduleLabel,
  shouldAllowRunMessageExpand,
  taskTypeLabel,
  triggerLabel,
  type MiCloudAccountSummary,
  type MiCloudReadErrorScope,
  type MiCloudReadErrorState,
  type MiCloudRunHistoryLimit,
  type MiCloudRunRecord,
  type MiCloudRunStatusFilter,
  type MiCloudStateResponse,
  type MiCloudTaskSummary,
  type MiCloudTaskType,
} from './micloudbackup/types';
import './micloudbackup/micloudbackup.css';

type MainTab = 'tasks' | 'accounts' | 'runs';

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
  const workbenchRef = useRef<HTMLDivElement | null>(null);
  const [tab, setTab] = useState<MainTab>('tasks');
  const [state, setState] = useState<MiCloudStateResponse | null>(null);
  const [loadStatus, setLoadStatus] = useState<WorkbenchLoadStatus>('loading');
  const [stateRefreshing, setStateRefreshing] = useState(false);
  const [readErrors, setReadErrors] = useState<MiCloudReadErrorState>(createEmptyMiCloudReadErrors);
  const activeReadError = useMemo(() => getActiveMiCloudReadError(readErrors), [readErrors]);
  const error = activeReadError?.message ?? '';
  const toast = useToast();
  const [accountFilter, setAccountFilter] = useState('all');
  const [taskTypeFilter, setTaskTypeFilter] = useState<'all' | MiCloudTaskType>('all');
  const [runStatusFilter, setRunStatusFilter] = useState<MiCloudRunStatusFilter>('all');
  const [runLimitSaving, setRunLimitSaving] = useState(false);
  const [expandedRunIds, setExpandedRunIds] = useState<Record<string, boolean>>({});
  const [busyTaskIds, setBusyTaskIds] = useState<Record<string, 'run' | 'stop'>>({});
  const [busyAccountIds, setBusyAccountIds] = useState<Record<string, boolean>>({});
  const busyTaskIdsRef = useRef<Set<string>>(new Set());
  const busyAccountIdsRef = useRef<Set<string>>(new Set());

  const { renderRebuildReport, reportModal } = useRebuildReport(tab === 'runs');
  const [compactRuns, setCompactRuns] = useState(() =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      && window.matchMedia('(max-width: 768px)').matches);
  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const mq = window.matchMedia('(max-width: 768px)');
    const update = () => setCompactRuns(mq.matches);
    update();
    mq.addEventListener('change', update);
    return () => mq.removeEventListener('change', update);
  }, []);

  const toggleRunExpanded = useCallback((runId: string) => {
    setExpandedRunIds((prev) => ({ ...prev, [runId]: !prev[runId] }));
  }, []);

  // Modals
  const [loginModalOpen, setLoginModalOpen] = useState(false);
  const [reloginAccount, setReloginAccount] = useState<MiCloudAccountSummary | null>(null);
  const [e2eeAccount, setE2eeAccount] = useState<MiCloudAccountSummary | null>(null);
  const [taskModalOpen, setTaskModalOpen] = useState(false);
  const [editingTask, setEditingTask] = useState<MiCloudTaskSummary | null>(null);
  const [confirmDeleteAccount, setConfirmDeleteAccount] = useState<MiCloudAccountSummary | null>(null);
  const [confirmDeleteTask, setConfirmDeleteTask] = useState<MiCloudTaskSummary | null>(null);
  const [batchModalOpen, setBatchModalOpen] = useState(false);
  const [tabRefreshing, setTabRefreshing] = useState(false);

  // Failed items & verify modals
  const [failedTaskId, setFailedTaskId] = useState<string | null>(null);
  const [failedModalSource, setFailedModalSource] = useState<'tasks' | 'runs'>('tasks');
  const [failedModalTriggerId, setFailedModalTriggerId] = useState<string | undefined>(undefined);
  const [failedModalRunId, setFailedModalRunId] = useState<string | null>(null);
  const [verifyTaskId, setVerifyTaskId] = useState<string | null>(null);
  const [verifySourceRunId, setVerifySourceRunId] = useState<string | null>(null);
  const [verifySessionId, setVerifySessionId] = useState(0);
  const verifySessionRef = useRef<VerifyModalSessionIdentity>({
    sessionId: 0,
    sourceRunId: null,
  });
  const [verifyActionSubmitted, setVerifyActionSubmitted] = useState(false);
  const verifyActionSubmittedRef = useRef(false);
  const [highlightedTaskId, setHighlightedTaskId] = useState<string | null>(null);
  const [locateSeq, setLocateSeq] = useState(0);
  const [tasksSnapshotStale, setTasksSnapshotStale] = useState(false);
  const tasksRef = useRef<MiCloudTaskSummary[]>([]);
  const pendingScrollTaskIdRef = useRef<string | null>(null);
  const highlightTimerRef = useRef<number | null>(null);
  const [modalBusy, setModalBusy] = useState(false);
  const [modalError, setModalError] = useState('');
  const [modalErrorSeq, setModalErrorSeq] = useState(0);

  const showModalError = useCallback((msg: string) => {
    setModalError(msg);
    setModalErrorSeq((s) => s + 1);
  }, []);

  // Full and partial reads publish to the same state; a later request owns it.
  const abortRef = useRef<AbortController | null>(null);
  const stateRefreshCtrlRef = useRef<AbortController | null>(null);
  const tabRefreshAbortRef = useRef<AbortController | null>(null);

  const beginRefresh = useCallback(() => {
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    return ctrl;
  }, []);

  const finishRefresh = useCallback((ctrl: AbortController) => {
    if (abortRef.current === ctrl) abortRef.current = null;
  }, []);

  const refreshState = useCallback(async (quiet = false): Promise<MiCloudStateResponse | null> => {
    const ctrl = beginRefresh();
    if (!quiet) {
      stateRefreshCtrlRef.current = ctrl;
      setStateRefreshing(true);
    }
    try {
      const resp = await mcbGet<MiCloudStateResponse>('state', ctrl.signal);
      if (!ctrl.signal.aborted) {
        setState(resp);
        setTasksSnapshotStale(false);
        setReadErrors((prev) => applyMiCloudReadSuccess(prev, 'state'));
        setLoadStatus('ready');
        return resp;
      }
    } catch (e) {
      if (!ctrl.signal.aborted) {
        const msg = e instanceof Error ? e.message : '无法读取小米云备份状态';
        setReadErrors((prev) => applyMiCloudReadFailure(prev, 'state', msg));
        setLoadStatus('error');
      }
    } finally {
      finishRefresh(ctrl);
      if (stateRefreshCtrlRef.current === ctrl) {
        stateRefreshCtrlRef.current = null;
        setStateRefreshing(false);
      }
    }
    return null;
  }, [beginRefresh, finishRefresh]);

  const refreshTasksOnly = useCallback(async (signal: AbortSignal) => {
    const resp = await mcbGet<{
      defaultDataRoot?: string;
      queue: MiCloudStateResponse['queue'];
      tasks: MiCloudTaskSummary[];
    }>('tasks', signal);
    if (signal.aborted) return null;
    setState((prev) =>
      prev ? {
        ...prev,
        defaultDataRoot: resp.defaultDataRoot ?? prev.defaultDataRoot,
        queue: resp.queue,
        tasks: resp.tasks,
      } : prev,
    );
    setTasksSnapshotStale(false);
    return resp.tasks;
  }, []);

  const handleRefreshCurrentTab = useCallback(async () => {
    if (!state) {
      if (stateRefreshing || tabRefreshing) return;
      await refreshState(false);
      return;
    }
    const ctrl = beginRefresh();
    tabRefreshAbortRef.current = ctrl;
    setTabRefreshing(true);
    const readScope: MiCloudReadErrorScope =
      tab === 'tasks' ? 'tasks' : tab === 'accounts' ? 'accounts' : 'state';
    try {
      if (tab === 'tasks') {
        await refreshTasksOnly(ctrl.signal);
        if (!ctrl.signal.aborted) {
          setReadErrors((prev) => applyMiCloudReadSuccess(prev, 'tasks'));
        }
      } else if (tab === 'accounts') {
        const resp = await mcbGet<{ accounts: MiCloudAccountSummary[] }>('accounts', ctrl.signal);
        if (!ctrl.signal.aborted) {
          setState((prev) => (prev ? { ...prev, accounts: resp.accounts } : prev));
          setReadErrors((prev) => applyMiCloudReadSuccess(prev, 'accounts'));
        }
      } else {
        const next = await mcbGet<MiCloudStateResponse>('state', ctrl.signal);
        if (!ctrl.signal.aborted) {
          setState(next);
          setTasksSnapshotStale(false);
          setReadErrors((prev) => applyMiCloudReadSuccess(prev, 'state'));
          setLoadStatus('ready');
        }
      }
    } catch (e) {
      if (!ctrl.signal.aborted) {
        const fallback =
          tab === 'tasks'
            ? '刷新备份任务失败'
            : tab === 'accounts'
              ? '刷新小米账号失败'
              : '刷新运行记录失败';
        const errMsg = e instanceof Error ? e.message : fallback;
        setReadErrors((prev) => applyMiCloudReadFailure(prev, readScope, errMsg));
        setLoadStatus('error');
        toast(errMsg);
      }
    } finally {
      finishRefresh(ctrl);
      if (tabRefreshAbortRef.current === ctrl) {
        tabRefreshAbortRef.current = null;
        setTabRefreshing(false);
      }
    }
  }, [beginRefresh, finishRefresh, refreshState, refreshTasksOnly, state, stateRefreshing, tab, tabRefreshing, toast]);

  const handleRetryReadError = useCallback(async () => {
    const retryScope = resolveMiCloudRetryScope(activeReadError, tab, state !== null);
    if (retryScope === 'state') {
      if (stateRefreshing || tabRefreshing) return;
      await refreshState(false);
      return;
    }
    await handleRefreshCurrentTab();
  }, [activeReadError, handleRefreshCurrentTab, refreshState, state, stateRefreshing, tab, tabRefreshing]);

  useLayoutEffect(() => {
    // Changing pages cancels that page's explicit read, not a global poll.
    setTabRefreshing(false);
    return () => {
      const ctrl = tabRefreshAbortRef.current;
      tabRefreshAbortRef.current = null;
      ctrl?.abort();
      if (ctrl) finishRefresh(ctrl);
    };
  }, [tab, finishRefresh]);

  useLayoutEffect(() => () => {
    abortRef.current?.abort();
  }, []);

  useEffect(() => {
    void refreshState(false);
  }, [refreshState]);

  const hasActiveQueue = Boolean(state?.queue.activeTaskId || (state?.queue.queuedTaskIds?.length ?? 0) > 0);
  useEffect(() => {
    const intervalMs = hasActiveQueue ? 2500 : 12000;
    const timer = window.setInterval(() => {
      if (!document.hidden && !abortRef.current) void refreshState(true);
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [hasActiveQueue, refreshState]);

  // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing fallback arrays; defer memoization refactor to dedicated follow-up.
  const accounts = state?.accounts ?? [];
  // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing fallback arrays; defer memoization refactor to dedicated follow-up.
  const tasks = state?.tasks ?? [];
  tasksRef.current = tasks;
  // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing fallback arrays; defer memoization refactor to dedicated follow-up.
  const recentRuns = state?.recentRuns ?? [];
  const accountById = useMemo(
    () => new Map(accounts.map((a) => [a.accountId, a])),
    [accounts],
  );
  const taskById = useMemo(
    () => new Map(tasks.map((t) => [t.id, t])),
    [tasks],
  );
  const failedTask = failedTaskId ? taskById.get(failedTaskId) : undefined;
  const verifyTask = useMemo(
    () => (verifyTaskId ? taskById.get(verifyTaskId) ?? null : null),
    [verifyTaskId, taskById],
  );

  const accountFilterState = useMemo(
    () => deriveAccountFilterState(accounts, accountFilter),
    [accounts, accountFilter],
  );

  useEffect(() => {
    if (accountFilter === 'all') return;
    if (accounts.length <= 1 || !accounts.some((a) => a.accountId === accountFilter)) {
      setAccountFilter('all');
    }
  }, [accounts, accountFilter]);

  const accountFilteredTasks = useMemo(
    () => filterTasksByAccount(tasks, accounts, accountFilterState.effectiveAccountId),
    [tasks, accounts, accountFilterState.effectiveAccountId],
  );

  const filteredTasks = useMemo(
    () =>
      taskTypeFilter === 'all'
        ? accountFilteredTasks
        : accountFilteredTasks.filter((t) => (t.taskType || 'gallery') === taskTypeFilter),
    [accountFilteredTasks, taskTypeFilter],
  );

  const runHistoryLimit = normalizeRunHistoryLimit(state?.runHistoryLimit);

  const accountFilteredRuns = useMemo(
    () => filterRunsByAccount(recentRuns, accounts, accountFilterState.effectiveAccountId),
    [recentRuns, accounts, accountFilterState.effectiveAccountId],
  );

  const completedRunsCount = useMemo(
    () => accountFilteredRuns.filter((r) => classifyRunStatusBucket(r) === 'completed').length,
    [accountFilteredRuns],
  );

  const errorRunsCount = useMemo(
    () => accountFilteredRuns.filter((r) => classifyRunStatusBucket(r) === 'error').length,
    [accountFilteredRuns],
  );

  const filteredRuns = useMemo(
    () => filterRunsByStatus(accountFilteredRuns, runStatusFilter),
    [accountFilteredRuns, runStatusFilter],
  );

  const runHistoryLimitOptions = useMemo(
    () =>
      MICLOUD_RUN_HISTORY_LIMITS.map((n) => ({
        value: String(n),
        label: `保留最近 ${n} 条`,
        description: `仅保留最新 ${n} 条运行记录`,
      })),
    [],
  );

  const handleRunHistoryLimitChange = async (nextVal: string) => {
    const nextLimit = normalizeRunHistoryLimit(Number(nextVal));
    if (nextLimit === runHistoryLimit || runLimitSaving) return;
    setRunLimitSaving(true);
    try {
      const resp = await mcbPost<{
        runHistoryLimit: MiCloudRunHistoryLimit;
        deletedCount: number;
        recentRuns: MiCloudRunRecord[];
      }>('runs/settings', { limit: nextLimit });
      const applied = normalizeRunHistoryLimit(resp.runHistoryLimit);
      const nextRuns = Array.isArray(resp.recentRuns) ? resp.recentRuns : null;
      const missingTasks = nextRuns ? hasUnmatchedRunTaskIds(nextRuns, tasksRef.current) : false;
      if (missingTasks) {
        setTasksSnapshotStale(true);
      }
      setState((prev) =>
        prev
          ? {
              ...prev,
              runHistoryLimit: applied,
              recentRuns: nextRuns ?? prev.recentRuns,
            }
          : prev,
      );
      toast(
        resp.deletedCount > 0
          ? `已改为保留最近 ${applied} 条，并清理 ${resp.deletedCount} 条较早记录`
          : `已改为保留最近 ${applied} 条运行记录`,
      );
      if (nextRuns && nextRuns.length > 0) {
        const ctrl = beginRefresh();
        try {
          const next = await mcbGet<MiCloudStateResponse>('state', ctrl.signal);
          if (!ctrl.signal.aborted) {
            setState(next);
            setTasksSnapshotStale(false);
            setReadErrors((prev) => applyMiCloudReadSuccess(prev, 'state'));
            setLoadStatus('ready');
          }
        } catch {
          // Keep the updated runs/limit already applied above; if unmatched task IDs
          // exist, tasksSnapshotStale stays true so they show "任务信息待刷新".
        } finally {
          finishRefresh(ctrl);
        }
      } else {
        setTasksSnapshotStale(false);
      }
    } catch (e) {
      toast(e instanceof Error ? e.message : '更新运行记录保留条数失败');
    } finally {
      setRunLimitSaving(false);
    }
  };

  const galleryTaskCount = useMemo(
    () => accountFilteredTasks.filter((t) => (t.taskType || 'gallery') === 'gallery').length,
    [accountFilteredTasks],
  );
  const recorderTaskCount = useMemo(
    () => accountFilteredTasks.filter((t) => t.taskType === 'recorder').length,
    [accountFilteredTasks],
  );
  const driveTaskCount = useMemo(
    () => accountFilteredTasks.filter((t) => t.taskType === 'drive').length,
    [accountFilteredTasks],
  );
  const noteTaskCount = useMemo(
    () => accountFilteredTasks.filter((t) => t.taskType === 'note').length,
    [accountFilteredTasks],
  );
  const contactTaskCount = useMemo(
    () => accountFilteredTasks.filter((t) => t.taskType === 'contact').length,
    [accountFilteredTasks],
  );
  const smsTaskCount = useMemo(
    () => accountFilteredTasks.filter((t) => t.taskType === 'sms').length,
    [accountFilteredTasks],
  );
  const calllogTaskCount = useMemo(
    () => accountFilteredTasks.filter((t) => t.taskType === 'calllog').length,
    [accountFilteredTasks],
  );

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

  const handleRefreshAccount = async (acct: MiCloudAccountSummary) => {
    if (busyAccountIdsRef.current.has(acct.accountId)) return;
    busyAccountIdsRef.current.add(acct.accountId);
    setBusyAccountIds((prev) => ({ ...prev, [acct.accountId]: true }));
    try {
      await mcbPost('accounts/refresh', { accountId: acct.accountId });
      toast(`已刷新账号「${acct.nickname}」状态`);
      await refreshState(true);
    } catch (e) {
      toast(e instanceof Error ? e.message : '刷新账号失败');
      await refreshState(true);
    } finally {
      busyAccountIdsRef.current.delete(acct.accountId);
      setBusyAccountIds((prev) => {
        const next = { ...prev };
        delete next[acct.accountId];
        return next;
      });
    }
  };

  const openFailedModal = useCallback(
    (taskId: string, source: 'tasks' | 'runs', triggerElementId?: string, runId?: string | null) => {
      setFailedModalSource(source);
      setFailedModalTriggerId(triggerElementId);
      setFailedModalRunId(source === 'runs' ? (runId ?? null) : null);
      setFailedTaskId(taskId);
    },
    [],
  );

  const locateTask = useCallback(
    (taskId: string) => {
      const target = taskById.get(taskId);
      if (!target) return;
      const updates = computeLocateTaskFilterUpdates(target, {
        effectiveAccountId: accountFilterState.effectiveAccountId,
        accountCount: accounts.length,
        taskTypeFilter,
      });
      if (updates.clearAccountFilter) {
        setAccountFilter('all');
      }
      if (updates.clearTaskTypeFilter) {
        setTaskTypeFilter('all');
      }
      pendingScrollTaskIdRef.current = taskId;
      setTab('tasks');
      setHighlightedTaskId(taskId);
      setLocateSeq((s) => s + 1);
      if (highlightTimerRef.current !== null) {
        window.clearTimeout(highlightTimerRef.current);
      }
      highlightTimerRef.current = window.setTimeout(() => {
        highlightTimerRef.current = null;
        setHighlightedTaskId((curr) => (curr === taskId ? null : curr));
      }, 2400);
    },
    [accountFilterState.effectiveAccountId, accounts.length, taskById, taskTypeFilter],
  );

  useEffect(() => () => {
    if (highlightTimerRef.current !== null) {
      window.clearTimeout(highlightTimerRef.current);
      highlightTimerRef.current = null;
    }
  }, []);

  useEffect(() => {
    if (tab !== 'tasks') return;
    const targetId = pendingScrollTaskIdRef.current;
    if (!targetId) return;
    const root = workbenchRef.current ?? document;
    const escaped =
      typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
        ? CSS.escape(targetId)
        : targetId.replace(/["\\]/g, '\\$&');
    const card = root.querySelector(`[data-testid="mcb-task-card-${escaped}"]`);
    if (!card) return;
    pendingScrollTaskIdRef.current = null;
    const reducedMotion =
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const cardEl = card as HTMLElement;
    if (typeof cardEl.scrollIntoView === 'function') {
      cardEl.scrollIntoView({
        behavior: reducedMotion ? 'auto' : 'smooth',
        block: 'center',
      });
    }
    if (typeof cardEl.focus === 'function') {
      cardEl.focus({ preventScroll: true });
    }
  }, [tab, locateSeq, filteredTasks]);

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

  const handleTaskAction = async (path: 'tasks/run' | 'tasks/stop', task: MiCloudTaskSummary, successMsg: string) => {
    if (busyTaskIdsRef.current.has(task.id)) return;
    const action: 'run' | 'stop' = path === 'tasks/stop' ? 'stop' : 'run';
    busyTaskIdsRef.current.add(task.id);
    setBusyTaskIds((prev) => ({ ...prev, [task.id]: action }));
    try {
      await mcbPost(path, { taskId: task.id });
      toast(successMsg);
      await refreshState(true);
    } catch (e) {
      toast(e instanceof Error ? e.message : '任务操作失败');
    } finally {
      busyTaskIdsRef.current.delete(task.id);
      setBusyTaskIds((prev) => {
        const next = { ...prev };
        delete next[task.id];
        return next;
      });
    }
  };

  const toolbarState = useMemo(() => deriveMiCloudToolbarState(state), [state]);
  const isRefreshing = stateRefreshing || tabRefreshing;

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
                          className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                          data-testid={`mcb-delete-task-${task.id}`}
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
            <>
          {accounts.length === 0 ? (
            <div className="mcb-card mcb-empty">
              <h2>尚未连接小米账号</h2>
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
                const isAccountBusy = Boolean(busyAccountIds[acct.accountId]);
                return (
                  <article key={acct.accountId} className="mcb-card" data-testid={`mcb-account-card-${acct.accountId}`}>
                    <div className="mcb-card-header">
                      <div className="mcb-card-title-wrap">
                        <div className="mcb-card-title-row">
                          <h2 className="mcb-card-title">{acct.nickname}</h2>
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
                          disabled={isAccountBusy}
                          aria-busy={isAccountBusy || undefined}
                          data-testid={`mcb-refresh-account-${acct.accountId}`}
                          onClick={() => void handleRefreshAccount(acct)}
                        >
                          {isAccountBusy ? '刷新中…' : '刷新状态'}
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
                          className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                          data-testid={`mcb-delete-account-${acct.accountId}`}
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
            </>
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

      <HyperGlassModal
        isOpen={Boolean(confirmDeleteAccount)}
        modalId="mcb-delete-account-modal"
        closeDisabled={modalBusy}
        title={`移除账号：${confirmDeleteAccount?.nickname || ''}`}
        onClose={() => {
          setModalError('');
          setConfirmDeleteAccount(null);
        }}
        footer={
          <div className="mcb-modal-footer-stack">
            {modalError ? (
              <div
                key={modalErrorSeq}
                role="alert"
                className="hg-modal-danger-box mcb-footer-alert is-attention-highlight"
                data-testid="mcb-delete-account-error"
              >
                <ScrollableRegion as="p" label="错误详情" className="mcb-footer-alert-text">
                  {modalError}
                </ScrollableRegion>
              </div>
            ) : null}
            <div className="mcb-modal-footer-actions">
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
                className="hg-btn hg-btn-danger"
                disabled={modalBusy}
                data-testid="mcb-confirm-delete-account-btn"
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
                    showModalError(e instanceof Error ? e.message : '移除账号失败');
                  } finally {
                    setModalBusy(false);
                  }
                }}
              >
                确认移除
              </button>
            </div>
          </div>
        }
      >
        <p className="hg-modal-warn-box">
          移除后将清理该账号在 NAS 上保存的登录凭据、端到端加密密钥与关联备份任务。<strong>不会</strong>删除 NAS 存储池中已备份的本地文件。
        </p>
      </HyperGlassModal>

      <HyperGlassModal
        isOpen={Boolean(confirmDeleteTask)}
        modalId="mcb-delete-task-modal"
        closeDisabled={modalBusy}
        title={`删除任务：${confirmDeleteTask?.name || ''}`}
        onClose={() => {
          setModalError('');
          setConfirmDeleteTask(null);
        }}
        footer={
          <div className="mcb-modal-footer-stack">
            {modalError ? (
              <div
                key={modalErrorSeq}
                role="alert"
                className="hg-modal-danger-box mcb-footer-alert is-attention-highlight"
                data-testid="mcb-delete-task-error"
              >
                <ScrollableRegion as="p" label="错误详情" className="mcb-footer-alert-text">
                  {modalError}
                </ScrollableRegion>
              </div>
            ) : null}
            <div className="mcb-modal-footer-actions">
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
                className="hg-btn hg-btn-danger"
                disabled={modalBusy}
                data-testid="mcb-confirm-delete-task-btn"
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
                    showModalError(e instanceof Error ? e.message : '删除任务失败');
                  } finally {
                    setModalBusy(false);
                  }
                }}
              >
                确认删除
              </button>
            </div>
          </div>
        }
      >
        <p className="hg-modal-info-box">
          删除任务仅移除任务配置与同步账本记录，<strong>不会</strong>删除 NAS 中已备份的本地文件。
        </p>
      </HyperGlassModal>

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
