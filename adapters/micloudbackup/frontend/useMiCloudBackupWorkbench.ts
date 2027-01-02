import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useToast } from '../../../frontend/src/components/NotificationCenterProvider';
import { type WorkbenchLoadStatus } from '../../../frontend/src/components/WorkbenchErrorState';
import { mcbGet, mcbPost } from './client';
import { useRebuildReport } from './RebuildReportAction';
import {
  computeLocateTaskFilterUpdates,
  hasUnmatchedRunTaskIds,
  type VerifyModalSessionIdentity,
} from './runRecovery';
import {
  MICLOUD_RUN_HISTORY_LIMITS,
  classifyRunStatusBucket,
  deriveAccountFilterState,
  deriveMiCloudToolbarState,
  filterRunsByAccount,
  filterRunsByStatus,
  filterTasksByAccount,
  normalizeRunHistoryLimit,
  type MiCloudRunHistoryLimit,
  type MiCloudRunStatusFilter,
} from './filters';
import {
  applyMiCloudReadFailure,
  applyMiCloudReadSuccess,
  createEmptyMiCloudReadErrors,
  getActiveMiCloudReadError,
  resolveMiCloudRetryScope,
  type MiCloudReadErrorScope,
  type MiCloudReadErrorState,
} from './recoveryGuidance';
import {
  type MiCloudAccountSummary,
  type MiCloudRunRecord,
  type MiCloudStateResponse,
  type MiCloudTaskSummary,
  type MiCloudTaskType,
} from './types';

export type MainTab = 'tasks' | 'accounts' | 'runs';

export function useMiCloudBackupWorkbench() {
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

  return {
    workbenchRef,
    tab, setTab,
    state, setState,
    loadStatus,
    readErrors,
    activeReadError,
    error,
    toast,
    stateRefreshing,
    tabRefreshing,
    isRefreshing,
    busyTaskIds,
    busyAccountIds,
    accountFilter, setAccountFilter,
    taskTypeFilter, setTaskTypeFilter,
    runStatusFilter, setRunStatusFilter,
    runLimitSaving,
    compactRuns,
    expandedRunIds,
    toggleRunExpanded,
    loginModalOpen, setLoginModalOpen,
    reloginAccount, setReloginAccount,
    e2eeAccount, setE2eeAccount,
    taskModalOpen, setTaskModalOpen,
    editingTask, setEditingTask,
    failedTaskId, setFailedTaskId,
    failedModalSource, setFailedModalSource,
    failedModalTriggerId, setFailedModalTriggerId,
    failedModalRunId, setFailedModalRunId,
    batchModalOpen, setBatchModalOpen,
    verifyTaskId, setVerifyTaskId,
    verifySourceRunId, setVerifySourceRunId,
    verifySessionId, setVerifySessionId,
    verifyActionSubmitted, setVerifyActionSubmitted,
    verifySessionRef,
    verifyActionSubmittedRef,
    tasksSnapshotStale,
    highlightedTaskId,
    beginRefresh,
    finishRefresh,
    refreshState,
    refreshTasksOnly,
    handleRefreshCurrentTab,
    handleRetryReadError,
    accounts,
    tasks,
    recentRuns,
    accountById,
    taskById,
    failedTask,
    verifyTask,
    accountFilterState,
    accountFilteredTasks,
    filteredTasks,
    runHistoryLimit,
    accountFilteredRuns,
    completedRunsCount,
    errorRunsCount,
    filteredRuns,
    runHistoryLimitOptions,
    handleRunHistoryLimitChange,
    galleryTaskCount,
    recorderTaskCount,
    driveTaskCount,
    noteTaskCount,
    contactTaskCount,
    smsTaskCount,
    calllogTaskCount,
    handleRefreshAccount,
    openFailedModal,
    locateTask,
    handleTaskAction,
    toolbarState,
    renderRebuildReport,
    reportModal,
  };
}

export type MiCloudBackupWorkbenchController = ReturnType<typeof useMiCloudBackupWorkbench>;
