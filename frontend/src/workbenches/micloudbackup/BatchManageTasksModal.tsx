import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { mcbPost } from './client';
import {
  formatBatchTaskActionToast,
  invertTaskSelection,
  pruneTaskSelection,
  resolveBatchTaskStatusMeta,
  resolveBatchToolbarMode,
  taskTypeLabel,
  toggleTaskSelection,
  type MiCloudAccountSummary,
  type MiCloudBatchTaskAction,
  type MiCloudBatchToolbarMetrics,
  type MiCloudBatchToolbarMode,
  type MiCloudTaskSummary,
} from './types';

function SelectAllIcon() {
  return (
    <svg
      className="mcb-batch-btn-icon"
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
      <rect x="4" y="4" width="13" height="13" rx="3" fill="currentColor" fillOpacity="var(--svg-duotone-opacity, 0.16)" />
      <rect x="4" y="4" width="13" height="13" rx="3" />
      <path d="m7.6 10.7 2.2 2.2 4.1-4.3" />
      <path d="M8.5 20h9.2a2.3 2.3 0 0 0 2.3-2.3V8.5" />
    </svg>
  );
}

function DeselectAllIcon() {
  return (
    <svg
      className="mcb-batch-btn-icon"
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
      <rect x="4.5" y="4.5" width="15" height="15" rx="3.5" fill="currentColor" fillOpacity="var(--svg-duotone-opacity, 0.16)" />
      <rect x="4.5" y="4.5" width="15" height="15" rx="3.5" />
      <line x1="8.5" y1="12" x2="15.5" y2="12" />
    </svg>
  );
}

function InvertSelectIcon() {
  return (
    <svg
      className="mcb-batch-btn-icon"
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
      <rect x="4.5" y="4.5" width="15" height="15" rx="3.5" />
      <path
        d="M8 4.5h8a3.5 3.5 0 0 1 3.5 3.5v8a3.5 3.5 0 0 1-3.5 3.5H8L19.5 4.5z"
        fill="currentColor"
        fillOpacity="var(--svg-duotone-opacity, 0.18)"
        stroke="none"
      />
      <path d="M8.5 10h6l-2-2" />
      <path d="M15.5 14h-6l2 2" />
    </svg>
  );
}

function getTaskTypeBadgeClass(taskType?: string): string {
  switch (taskType) {
    case 'recorder':
      return 'mcb-badge-recorder';
    case 'drive':
      return 'mcb-badge-drive';
    case 'note':
      return 'mcb-badge-note';
    case 'contact':
      return 'mcb-badge-contact';
    case 'sms':
      return 'mcb-badge-sms';
    case 'calllog':
      return 'mcb-badge-calllog';
    case 'gallery':
    default:
      return 'mcb-badge-primary';
  }
}

export interface BatchManageTasksModalProps {
  isOpen: boolean;
  tasks: readonly MiCloudTaskSummary[];
  accounts: readonly MiCloudAccountSummary[];
  onClose: () => void;
  onTasksChanged: () => Promise<readonly MiCloudTaskSummary[] | null>;
  onNotify: (message: string) => void;
}

interface BatchErrorEntry {
  taskId: string;
  taskName: string;
  message: string;
}

export function BatchManageTasksModal({
  isOpen,
  tasks,
  accounts,
  onClose,
  onTasksChanged,
  onNotify,
}: BatchManageTasksModalProps) {
  const [rawSelectedIds, setRawSelectedIds] = useState<string[]>([]);
  const [pendingPanel, setPendingPanel] = useState<null | 'verify' | 'delete'>(null);
  const [busy, setBusy] = useState(false);
  const [progressText, setProgressText] = useState('');
  const [batchErrors, setBatchErrors] = useState<BatchErrorEntry[]>([]);
  const [toolbarEl, setToolbarEl] = useState<HTMLDivElement | null>(null);
  const leftGroupRef = useRef<HTMLDivElement | null>(null);
  const rightGroupRef = useRef<HTMLDivElement | null>(null);
  const activeRunRef = useRef<symbol | null>(null);
  const metricsRef = useRef<MiCloudBatchToolbarMetrics | null>(null);
  const [toolbarMode, setToolbarMode] = useState<MiCloudBatchToolbarMode>('full');
  const selectAllBtnRef = useRef<HTMLButtonElement | null>(null);
  const clearAllBtnRef = useRef<HTMLButtonElement | null>(null);
  const runBtnRef = useRef<HTMLButtonElement | null>(null);
  const verifyBtnRef = useRef<HTMLButtonElement | null>(null);
  const deleteBtnRef = useRef<HTMLButtonElement | null>(null);
  const verifyCancelBtnRef = useRef<HTMLButtonElement | null>(null);
  const deleteCancelBtnRef = useRef<HTMLButtonElement | null>(null);
  const errorDismissBtnRef = useRef<HTMLButtonElement | null>(null);
  const pendingFocusRef = useRef<
    | null
    | 'select-all'
    | 'clear-all'
    | 'run'
    | 'verify-btn'
    | 'delete-btn'
    | 'verify-panel'
    | 'delete-panel'
    | 'error-dismiss'
    | 'dialog'
  >(null);
  const [focusSeq, setFocusSeq] = useState(0);

  const requestFocus = (
    target:
      | 'select-all'
      | 'clear-all'
      | 'run'
      | 'verify-btn'
      | 'delete-btn'
      | 'verify-panel'
      | 'delete-panel'
      | 'error-dismiss'
      | 'dialog',
  ) => {
    pendingFocusRef.current = target;
    setFocusSeq((s) => s + 1);
  };

  useLayoutEffect(() => () => { activeRunRef.current = null; }, [isOpen]);

  useEffect(() => {
    if (isOpen) {
      pendingFocusRef.current = null;
      setRawSelectedIds([]);
      setPendingPanel(null);
      setBusy(false);
      setProgressText('');
      setBatchErrors([]);
    }
  }, [isOpen]);

  useLayoutEffect(() => {
    if (!isOpen || !toolbarEl) {
      return undefined;
    }
    const currentGap = () => Number.parseFloat(window.getComputedStyle(toolbarEl).columnGap) || 0;
    let disposed = false;

    const syncClasses = (mode: MiCloudBatchToolbarMode) => {
      toolbarEl.classList.toggle('is-left-compact', mode !== 'full');
      toolbarEl.classList.toggle('is-right-compact', mode === 'collapse-both' || mode === 'stack-compact');
      toolbarEl.classList.toggle('is-stacked', mode === 'stack-compact');
    };

    const measureAndApply = () => {
      if (disposed) return;
      const leftEl = leftGroupRef.current;
      const rightEl = rightGroupRef.current;
      if (!leftEl || !rightEl) return;

      toolbarEl.classList.remove('is-left-compact', 'is-right-compact', 'is-stacked');
      const fullLeftWidth = Math.max(leftEl.offsetWidth, leftEl.scrollWidth);
      const fullRightWidth = Math.max(rightEl.offsetWidth, rightEl.scrollWidth);

      toolbarEl.classList.add('is-left-compact', 'is-right-compact');
      const compactLeftWidth = Math.max(leftEl.offsetWidth, leftEl.scrollWidth);
      const compactRightWidth = Math.max(rightEl.offsetWidth, rightEl.scrollWidth);

      const metrics: MiCloudBatchToolbarMetrics = {
        fullLeftWidth,
        compactLeftWidth,
        fullRightWidth,
        compactRightWidth,
        minGap: currentGap(),
      };
      metricsRef.current = metrics;

      const nextMode = resolveBatchToolbarMode(toolbarEl.clientWidth, metrics);
      syncClasses(nextMode);
      setToolbarMode((prev) => (prev === nextMode ? prev : nextMode));
    };

    const applyFromCache = () => {
      if (disposed) return;
      if (!metricsRef.current) {
        measureAndApply();
        return;
      }
      const nextMode = resolveBatchToolbarMode(toolbarEl.clientWidth, { ...metricsRef.current, minGap: currentGap() });
      syncClasses(nextMode);
      setToolbarMode((prev) => (prev === nextMode ? prev : nextMode));
    };

    measureAndApply();

    let resizeObserver: ResizeObserver | null = null;
    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(() => applyFromCache());
      resizeObserver.observe(toolbarEl);
    } else if (typeof window !== 'undefined') {
      window.addEventListener('resize', applyFromCache);
    }

    const mediaQueries =
      typeof window !== 'undefined' && typeof window.matchMedia === 'function'
        ? ['(max-width: 768px)', '(max-width: 639px)'].map((query) => window.matchMedia(query))
        : [];
    const handleMqChange = () => measureAndApply();
    for (const mq of mediaQueries) {
      if (typeof mq.addEventListener === 'function') {
        mq.addEventListener('change', handleMqChange);
      } else if (typeof mq.addListener === 'function') {
        mq.addListener(handleMqChange);
      }
    }

    if (typeof document !== 'undefined' && document.fonts?.ready) {
      void document.fonts.ready.then(() => {
        if (!disposed) {
          measureAndApply();
        }
      });
    }

    return () => {
      disposed = true;
      resizeObserver?.disconnect();
      if (!resizeObserver && typeof window !== 'undefined') {
        window.removeEventListener('resize', applyFromCache);
      }
      for (const mq of mediaQueries) {
        if (typeof mq.removeEventListener === 'function') {
          mq.removeEventListener('change', handleMqChange);
        } else if (typeof mq.removeListener === 'function') {
          mq.removeListener(handleMqChange);
        }
      }
    };
  }, [isOpen, toolbarEl]);

  const taskIds = useMemo(() => tasks.map((t) => t.id), [tasks]);
  const failedTaskIds = useMemo(
    () => tasks.filter((t) => t.failedCount > 0).map((t) => t.id),
    [tasks],
  );
  const selectedIds = useMemo(
    () => pruneTaskSelection(taskIds, rawSelectedIds),
    [taskIds, rawSelectedIds],
  );
  const selectedSet = useMemo(() => new Set(selectedIds), [selectedIds]);

  useEffect(() => {
    if (selectedIds.length === 0 && pendingPanel !== null) {
      setPendingPanel(null);
    }
  }, [selectedIds.length, pendingPanel]);

  const allSelected = tasks.length > 0 && selectedIds.length === tasks.length;
  const hasSelection = selectedIds.length > 0;
  const hasFailedTasks = failedTaskIds.length > 0;
  const hasSelectedFailed = useMemo(
    () => tasks.some((t) => selectedSet.has(t.id) && t.failedCount > 0),
    [tasks, selectedSet],
  );

  useLayoutEffect(() => {
    if (!isOpen) {
      pendingFocusRef.current = null;
      return;
    }
    const target = pendingFocusRef.current;
    if (!target) {
      return;
    }
    if (busy && target !== 'dialog') {
      return;
    }
    const dialogEl = toolbarEl?.closest<HTMLElement>('[role="dialog"]') ?? null;
    const isUsable = (el: HTMLButtonElement | null): el is HTMLButtonElement =>
      Boolean(el && el.isConnected && !el.disabled);

    let focusTarget: HTMLElement | null = null;
    switch (target) {
      case 'select-all':
        focusTarget = isUsable(selectAllBtnRef.current)
          ? selectAllBtnRef.current
          : isUsable(clearAllBtnRef.current)
            ? clearAllBtnRef.current
            : dialogEl;
        break;
      case 'clear-all':
        focusTarget = isUsable(clearAllBtnRef.current)
          ? clearAllBtnRef.current
          : isUsable(selectAllBtnRef.current)
            ? selectAllBtnRef.current
            : dialogEl;
        break;
      case 'run':
        focusTarget = isUsable(runBtnRef.current)
          ? runBtnRef.current
          : isUsable(selectAllBtnRef.current)
            ? selectAllBtnRef.current
            : dialogEl;
        break;
      case 'verify-btn':
        focusTarget = isUsable(verifyBtnRef.current)
          ? verifyBtnRef.current
          : isUsable(selectAllBtnRef.current)
            ? selectAllBtnRef.current
            : dialogEl;
        break;
      case 'delete-btn':
        focusTarget = isUsable(deleteBtnRef.current)
          ? deleteBtnRef.current
          : isUsable(selectAllBtnRef.current)
            ? selectAllBtnRef.current
            : dialogEl;
        break;
      case 'verify-panel':
        focusTarget = isUsable(verifyCancelBtnRef.current) ? verifyCancelBtnRef.current : null;
        break;
      case 'delete-panel':
        focusTarget = isUsable(deleteCancelBtnRef.current) ? deleteCancelBtnRef.current : null;
        break;
      case 'error-dismiss':
        focusTarget = isUsable(errorDismissBtnRef.current) ? errorDismissBtnRef.current : null;
        break;
      case 'dialog':
        focusTarget = dialogEl;
        break;
    }

    if (!focusTarget) {
      return;
    }
    pendingFocusRef.current = null;
    const root = focusTarget.getRootNode?.() as Document | ShadowRoot | undefined;
    const activeEl = (root && 'activeElement' in root ? root.activeElement : null) ?? document.activeElement;
    if (activeEl !== focusTarget) {
      focusTarget.focus({ preventScroll: true });
    }
  }, [isOpen, focusSeq, busy, pendingPanel, batchErrors.length, hasSelection, allSelected, tasks.length, toolbarEl]);

  const handleToggleOne = (taskId: string) => {
    if (busy) return;
    setRawSelectedIds((prev) => toggleTaskSelection(pruneTaskSelection(taskIds, prev), taskId));
  };

  const executeBatchAction = async (action: MiCloudBatchTaskAction) => {
    if (!isOpen || busy || activeRunRef.current || selectedIds.length === 0) return;
    const targets = tasks.filter((t) => selectedSet.has(t.id));
    if (targets.length === 0) return;

    const run = Symbol();
    activeRunRef.current = run;
    const isCurrent = () => activeRunRef.current === run;

    setBusy(true);
    setPendingPanel(null);
    setBatchErrors([]);
    requestFocus('dialog');

    let succeeded = 0;
    let skippedActive = 0;
    let skippedNoFailed = 0;
    let skippedRebuildPending = 0;
    const failures: BatchErrorEntry[] = [];

    for (let i = 0; i < targets.length; i += 1) {
      // Requests already submitted may have completed on the NAS; stop only
      // the remaining client-side sequence when this dialog no longer owns it.
      if (!isCurrent()) return;
      const task = targets[i];
      setProgressText(`正在处理 ${i + 1} / ${targets.length}：${task.name}`);
      try {
        if (action === 'retry_failed') {
          if (task.failedCount <= 0) {
            skippedNoFailed += 1;
            continue;
          }
          if (task.rebuildPending) {
            skippedRebuildPending += 1;
            continue;
          }
        }
        if (task.blockedCode === 'REBUILD_REVIEW_REQUIRED' && action !== 'delete') {
          throw new Error('旧版重建记录不能直接用于备份或校验');
        }
        if (action === 'delete') {
          await mcbPost('tasks/delete', { taskId: task.id });
          succeeded += 1;
        } else if (action === 'run') {
          const resp = await mcbPost<{
            queued?: boolean;
            alreadyRunning?: boolean;
            alreadyQueued?: boolean;
          }>('tasks/run', { taskId: task.id });
          if (resp.queued === false && (resp.alreadyRunning || resp.alreadyQueued)) {
            skippedActive += 1;
          } else {
            succeeded += 1;
          }
        } else if (action === 'retry_failed') {
          const resp = await mcbPost<{
            queued?: boolean;
            alreadyRunning?: boolean;
            alreadyQueued?: boolean;
            rebuildPending?: boolean;
            skipped?: boolean;
            reason?: string;
            mode?: string;
          }>('tasks/retry-failed', { taskId: task.id, retryFailedOnly: true });
          if (resp.queued === false && (resp.rebuildPending || resp.reason === 'rebuild_pending')) {
            skippedRebuildPending += 1;
          } else if (resp.queued === false && (resp.alreadyRunning || resp.alreadyQueued)) {
            skippedActive += 1;
          } else if (resp.queued === false) {
            failures.push({
              taskId: task.id,
              taskName: task.name,
              message: '未能加入失败项重试队列',
            });
          } else if (resp.mode && resp.mode !== 'retry_failed') {
            failures.push({
              taskId: task.id,
              taskName: task.name,
              message: '后端未按普通失败项重试入队，请刷新任务状态后检查是否已转为待重建',
            });
          } else {
            succeeded += 1;
          }
        } else {
          const mode = action === 'verify_deep' ? 'deep' : 'quick';
          const resp = await mcbPost<{
            queued?: boolean;
            alreadyRunning?: boolean;
            alreadyQueued?: boolean;
          }>('tasks/verify', { taskId: task.id, mode });
          if (resp.queued === false && (resp.alreadyRunning || resp.alreadyQueued)) {
            skippedActive += 1;
          } else {
            succeeded += 1;
          }
        }
      } catch (e) {
        failures.push({
          taskId: task.id,
          taskName: task.name,
          message: e instanceof Error ? e.message : '请求失败',
        });
      }
    }

    if (!isCurrent()) return;
    setProgressText('正在刷新任务列表…');
    let remaining: readonly MiCloudTaskSummary[] | null = null;
    try {
      remaining = await onTasksChanged();
    } catch {
      // Errors refreshing the task list are surfaced by the parent workbench.
    }
    if (!isCurrent()) return;
    activeRunRef.current = null;
    setProgressText('');
    setBusy(false);

    onNotify(
      formatBatchTaskActionToast(action, {
        succeeded,
        skippedActive,
        failed: failures.length,
        skippedNoFailed,
        skippedRebuildPending,
      }),
    );

    if (failures.length > 0) {
      setBatchErrors(failures);
      setRawSelectedIds(failures.map((f) => f.taskId));
      requestFocus('error-dismiss');
    } else {
      setRawSelectedIds([]);
      if (action === 'delete' && remaining?.length === 0) {
        onClose();
      } else {
        requestFocus('select-all');
      }
    }
  };

  return (
    <HyperGlassModal
      isOpen={isOpen}
      modalId="mcb-batch-tasks-modal"
      dialogTestId="mcb-batch-tasks-dialog"
      size="wide"
      title="批量管理备份任务"
      subtitle={`共 ${tasks.length} 个任务 · 已选 ${selectedIds.length} 个`}
      closeDisabled={busy}
      onClose={onClose}
    >
      <div className="mcb-batch-shell">
        <div
          ref={setToolbarEl}
          className={`mcb-batch-toolbar${toolbarMode !== 'full' ? ' is-left-compact' : ''}${toolbarMode === 'collapse-both' || toolbarMode === 'stack-compact' ? ' is-right-compact' : ''}${toolbarMode === 'stack-compact' ? ' is-stacked' : ''}`}
          data-toolbar-mode={toolbarMode}
          role="toolbar"
          aria-label="批量选择与操作"
        >
          <div ref={leftGroupRef} className="mcb-batch-select-group">
            <button
              ref={selectAllBtnRef}
              type="button"
              className="hg-btn mcb-batch-btn"
              disabled={busy || tasks.length === 0 || allSelected}
              aria-label="全选"
              title="全选"
              onClick={() => {
                setRawSelectedIds(taskIds);
                requestFocus('clear-all');
              }}
              data-testid="mcb-batch-select-all"
            >
              <SelectAllIcon />
              <span className="mcb-batch-btn-label">全选</span>
            </button>
            <button
              ref={clearAllBtnRef}
              type="button"
              className="hg-btn mcb-batch-btn"
              disabled={busy || !hasSelection}
              aria-label="取消全选"
              title="取消全选"
              onClick={() => {
                setRawSelectedIds([]);
                requestFocus('select-all');
              }}
              data-testid="mcb-batch-clear-all"
            >
              <DeselectAllIcon />
              <span className="mcb-batch-btn-label">取消全选</span>
            </button>
            <button
              type="button"
              className="hg-btn mcb-batch-btn"
              disabled={busy || tasks.length === 0}
              aria-label="反选"
              title="反选"
              onClick={() => setRawSelectedIds((prev) => invertTaskSelection(taskIds, pruneTaskSelection(taskIds, prev)))}
              data-testid="mcb-batch-invert"
            >
              <InvertSelectIcon />
              <span className="mcb-batch-btn-label">反选</span>
            </button>
            <button
              type="button"
              className="hg-btn mcb-batch-btn"
              disabled={busy || !hasFailedTasks}
              aria-label="选失败"
              title="选失败"
              onClick={() => setRawSelectedIds(failedTaskIds)}
              data-testid="mcb-batch-select-failed"
            >
              <HyperGlassIcon name="alert-triangle" size={15} className="mcb-batch-btn-icon" />
              <span className="mcb-batch-btn-label">选失败</span>
            </button>
          </div>

          <div ref={rightGroupRef} className="mcb-batch-action-group">
            <button
              ref={runBtnRef}
              type="button"
              className="hg-btn hg-btn-primary mcb-batch-btn"
              disabled={busy || !hasSelection}
              aria-label="立即备份"
              title="立即备份"
              onClick={() => void executeBatchAction('run')}
              data-testid="mcb-batch-run"
            >
              <HyperGlassIcon name="play" size={15} className="mcb-batch-btn-icon" />
              <span className="mcb-batch-btn-label">立即备份</span>
            </button>
            <button
              type="button"
              className="hg-btn mcb-batch-btn"
              disabled={busy || !hasSelectedFailed}
              aria-label="重试失败项"
              title="重试失败项"
              onClick={() => void executeBatchAction('retry_failed')}
              data-testid="mcb-batch-retry-failed"
            >
              <HyperGlassIcon name="refresh" size={15} className="mcb-batch-btn-icon" />
              <span className="mcb-batch-btn-label">重试失败项</span>
            </button>
            <button
              ref={verifyBtnRef}
              type="button"
              className="hg-btn mcb-batch-btn"
              disabled={busy || !hasSelection}
              aria-label="校验"
              title="校验"
              aria-expanded={pendingPanel === 'verify'}
              onClick={() => {
                const next = pendingPanel === 'verify' ? null : 'verify';
                setPendingPanel(next);
                if (next === 'verify') {
                  requestFocus('verify-panel');
                }
              }}
              data-testid="mcb-batch-verify"
            >
              <HyperGlassIcon name="shield-check" size={15} className="mcb-batch-btn-icon" />
              <span className="mcb-batch-btn-label">校验</span>
            </button>
            <button
              ref={deleteBtnRef}
              type="button"
              className="hg-btn hg-btn-danger-subtle mcb-batch-btn"
              disabled={busy || !hasSelection}
              aria-label="删除"
              title="删除"
              aria-expanded={pendingPanel === 'delete'}
              onClick={() => {
                const next = pendingPanel === 'delete' ? null : 'delete';
                setPendingPanel(next);
                if (next === 'delete') {
                  requestFocus('delete-panel');
                }
              }}
              data-testid="mcb-batch-delete"
            >
              <HyperGlassIcon name="trash-uninstall" size={15} className="mcb-batch-btn-icon" />
              <span className="mcb-batch-btn-label">删除</span>
            </button>
          </div>
        </div>

        {pendingPanel === 'verify' && hasSelection ? (
          <div className="hg-modal-info-box mcb-batch-inline-panel" data-testid="mcb-batch-verify-panel">
            <p className="mcb-batch-inline-panel-text">
              为已选的 <strong>{selectedIds.length}</strong> 个任务选择完整性校验模式：
            </p>
            <div className="mcb-batch-inline-panel-actions">
              <button
                ref={verifyCancelBtnRef}
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={busy}
                onClick={() => {
                  setPendingPanel(null);
                  requestFocus('verify-btn');
                }}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={busy}
                onClick={() => void executeBatchAction('verify_deep')}
                data-testid="mcb-batch-verify-deep"
              >
                深度校验
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm hg-btn-primary"
                disabled={busy}
                onClick={() => void executeBatchAction('verify_quick')}
                data-testid="mcb-batch-verify-quick"
              >
                快速校验
              </button>
            </div>
          </div>
        ) : null}

        {pendingPanel === 'delete' && hasSelection ? (
          <div className="hg-modal-danger-box mcb-batch-inline-panel" role="alert" data-testid="mcb-batch-delete-panel">
            <p className="mcb-batch-inline-panel-text">
              确认删除已选的 <strong>{selectedIds.length}</strong> 个备份任务？仅移除任务配置与同步账本记录，<strong>不会</strong>删除 NAS 中已备份的本地文件。
            </p>
            <div className="mcb-batch-inline-panel-actions">
              <button
                ref={deleteCancelBtnRef}
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={busy}
                onClick={() => {
                  setPendingPanel(null);
                  requestFocus('delete-btn');
                }}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm hg-btn-danger"
                disabled={busy}
                onClick={() => void executeBatchAction('delete')}
                data-testid="mcb-batch-confirm-delete"
              >
                确认删除 ({selectedIds.length})
              </button>
            </div>
          </div>
        ) : null}

        {busy && progressText ? (
          <div className="mcb-batch-status-bar" aria-live="polite">
            {progressText}
          </div>
        ) : null}

        {batchErrors.length > 0 ? (
          <div className="hg-modal-danger-box mcb-batch-error-list" role="alert" data-testid="mcb-batch-errors">
            <div className="mcb-batch-error-header">
              <strong>部分任务操作失败（已保留勾选方便重试）</strong>
              <button
                ref={errorDismissBtnRef}
                type="button"
                className="hg-btn hg-btn-sm"
                onClick={() => {
                  setBatchErrors([]);
                  requestFocus(hasSelection ? 'run' : 'select-all');
                }}
              >
                知道了
              </button>
            </div>
            {batchErrors.map((err) => (
              <span key={err.taskId}>
                「{err.taskName}」：{err.message}
              </span>
            ))}
          </div>
        ) : null}

        {tasks.length === 0 ? (
          <div className="mcb-empty">
            <p>暂无备份任务</p>
          </div>
        ) : (
          <div className="mcb-batch-list" role="list" aria-label="备份任务选择列表">
            {tasks.map((task) => {
              const checked = selectedSet.has(task.id);
              const stMeta = resolveBatchTaskStatusMeta(task);
              const verifySum = task.lastVerifySummary;
              const verifyAnomaly = verifySum
                ? verifySum.missingCount + verifySum.mismatchCount + verifySum.unreadableCount
                : 0;
              return (
                <div
                  key={task.id}
                  role="listitem"
                  className={`mcb-batch-row${checked ? ' is-selected' : ''}${busy ? ' is-disabled' : ''}`}
                  data-testid={`mcb-batch-row-${task.id}`}
                  onClick={() => handleToggleOne(task.id)}
                >
                  <div
                    className="mcb-batch-row-check"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <HyperGlassCheckbox
                      checked={checked}
                      disabled={busy}
                      ariaLabel={`选择任务 ${task.name}`}
                      testId={`mcb-batch-check-${task.id}`}
                      onChange={() => handleToggleOne(task.id)}
                    />
                  </div>
                  <div className="mcb-batch-row-main">
                    <div className="mcb-batch-row-head">
                      <span className="mcb-batch-row-name" title={task.name}>
                        {task.name}
                      </span>
                      <div className="mcb-batch-row-badges">
                        <span className={`mcb-badge ${getTaskTypeBadgeClass(task.taskType)}`}>
                          {taskTypeLabel(task.taskType)}
                        </span>
                        <span className={`mcb-badge mcb-badge-${stMeta.tone}`}>
                          {stMeta.label}
                        </span>
                        {task.blockedCode ? (
                          <span className="mcb-badge mcb-badge-danger">
                            {task.blockedCode === 'REBUILD_REVIEW_REQUIRED' ? '旧版重建记录' : task.blockedCode === 'TASK_DIR_CONFLICT' ? '目录冲突' : '已阻塞'}
                          </span>
                        ) : null}
                      </div>
                    </div>
                    <div className="mcb-batch-row-meta">
                      {accounts.length > 1 && task.accountLabel ? (
                        <span className="mcb-batch-row-acct">{task.accountLabel}</span>
                      ) : null}
                      <span className="mcb-batch-row-dir" title={task.targetDir}>
                        {task.targetDir}
                      </span>
                      <span className="mcb-batch-row-stats hg-tabular-nums">
                        已同步 {task.syncedCount}
                        {task.failedCount > 0 ? (
                          <>
                            {' · '}
                            <span className="mcb-run-count-fail">失败 {task.failedCount}</span>
                          </>
                        ) : null}
                        {verifyAnomaly > 0 ? ` · 校验异常 ${verifyAnomaly}` : ''}
                      </span>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </HyperGlassModal>
  );
}
