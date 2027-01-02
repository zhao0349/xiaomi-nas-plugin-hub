import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import { ProgressBar } from '../../../frontend/src/components/ProgressBar';
import { ScrollableRegion } from '../../../frontend/src/components/ScrollableRegion';
import './VerifyModal.css';
import { mcbGet, mcbPost } from './client';
import {
  formatBytes,
  formatTimestamp,
  type MiCloudRepairAction,
  type MiCloudRunRecord,
  type MiCloudTaskSummary,
  type MiCloudVerifyItem,
  type MiCloudVerifyMode,
  type MiCloudVerifyReport,
  type MiCloudVerifySummary,
} from './types';

type RowActionChoice = MiCloudRepairAction | 'skip';

export interface VerifyReloadTrigger {
  taskId: string;
  runtimeState: string;
  summaryKey: string;
  latestVerifyRunMarker: string;
}

export function computeLatestVerifyRunMarker(
  recentRuns: readonly MiCloudRunRecord[],
  taskId: string,
): string {
  if (!taskId) return '';
  const latest = recentRuns.find(
    (run) => run.taskId === taskId && (run.triggerType === 'verify' || run.triggerType === 'repair'),
  );
  if (!latest) return '';
  return `${latest.runId}:${latest.status}:${latest.finishedAt ?? ''}`;
}

export function getVerifySummaryFingerprint(summary: MiCloudVerifySummary | null | undefined): string {
  if (!summary) return 'none';
  return [
    summary.checkedAt,
    summary.mode,
    summary.status,
    summary.totalChecked,
    summary.okCount,
    summary.missingCount,
    summary.mismatchCount,
    summary.suspectedCorruptedCount,
    summary.unreadableCount,
    summary.prunedDeletedCount ?? 0,
    summary.truncated ? 1 : 0,
  ].join(':');
}

export function shouldReloadVerifyReport(
  prev: VerifyReloadTrigger,
  next: VerifyReloadTrigger,
): boolean {
  if (!next.taskId) return false;
  if (prev.taskId !== next.taskId) return true;
  if (prev.runtimeState !== 'idle' && next.runtimeState === 'idle') return true;
  if (prev.summaryKey !== next.summaryKey) return true;
  if (next.runtimeState === 'idle' && prev.latestVerifyRunMarker !== next.latestVerifyRunMarker) return true;
  return false;
}

export interface RepairActionCounts {
  redownload: number;
  overwrite: number;
  copy: number;
  forget: number;
  total: number;
}

export function resolveRepairActionCopy(counts: RepairActionCounts): {
  emptyHint: string;
  submitLabel: string;
  queuedNotice: string;
  errorFallback: string;
} {
  const emptyHint = '未勾选任何处理项';
  if (counts.total > 0 && counts.forget === counts.total) {
    return {
      emptyHint,
      submitLabel: `移除所选记录 (${counts.forget})`,
      queuedNotice: `已将 ${counts.total} 项失效记录加入清理队列`,
      errorFallback: '发起清理失败',
    };
  }
  if (counts.forget > 0 && counts.forget < counts.total) {
    return {
      emptyHint,
      submitLabel: `执行所选处理 (${counts.total})`,
      queuedNotice: `已将 ${counts.total} 项异常处理加入队列`,
      errorFallback: '发起处理失败',
    };
  }
  return {
    emptyHint,
    submitLabel: `开始补拉所选项 (${counts.total})`,
    queuedNotice: `已将 ${counts.total} 项异常文件加入补拉队列`,
    errorFallback: '发起补拉失败',
  };
}

export function formatVerifyEnqueueNotice(
  taskName: string,
  queuedText: string,
  resp: { queued?: boolean; alreadyRunning?: boolean; alreadyQueued?: boolean },
): string {
  if (resp.queued === false) {
    if (resp.alreadyRunning) {
      return `「${taskName}」正在执行中，请等待当前操作完成`;
    }
    if (resp.alreadyQueued) {
      return `「${taskName}」已在队列中，请等待当前操作完成`;
    }
    return '该任务已在运行或排队中，请等待当前操作完成';
  }
  return queuedText;
}

const VERIFY_MODE_OPTIONS = [
  { value: 'quick' as MiCloudVerifyMode, label: '快速校验（存在性与大小）' },
  { value: 'deep' as MiCloudVerifyMode, label: '深度校验（重算 SHA-1）' },
];

const MISMATCH_ACTION_OPTIONS = [
  { value: 'skip' as RowActionChoice, label: '跳过' },
  { value: 'overwrite' as RowActionChoice, label: '覆盖重下' },
  { value: 'copy' as RowActionChoice, label: '另存副本' },
];

function statusLabel(item: MiCloudVerifyItem): { text: string; tone: string } {
  if (item.cloudDeleted) return { text: '云端已删除', tone: 'neutral' };
  if (item.status === 'missing') return { text: '本地缺失', tone: 'danger' };
  if (item.status === 'unreadable') return { text: '无法读取', tone: 'warning' };
  if (item.suspectedCorrupted) {
    return {
      text: item.status === 'sha1_mismatch' ? '疑似损坏（SHA-1）' : '疑似损坏',
      tone: 'danger',
    };
  }
  if (item.status === 'sha1_mismatch') return { text: 'SHA-1 不一致', tone: 'warning' };
  return { text: '大小不一致', tone: 'warning' };
}

export function getVerifyCauseGuidance(
  item: Pick<MiCloudVerifyItem, 'status' | 'suspectedCorrupted' | 'cloudDeleted'>,
): string {
  if (item.cloudDeleted) {
    return '云端已删除该文件，无法补拉，本地文件已保留';
  }
  if (item.status === 'missing') {
    return '本地目录未找到该文件';
  }
  if (item.status === 'unreadable') {
    return '本地文件无法读取，可能是权限不足或磁盘异常';
  }
  if (item.suspectedCorrupted) {
    return item.status === 'sha1_mismatch'
      ? '本地文件校验值异常且疑似损坏'
      : '本地文件远小于云端，可能未下载完整或已损坏';
  }
  if (item.status === 'sha1_mismatch') {
    return '本地文件内容与云端不一致，可能已被修改';
  }
  return '本地文件大小与云端不一致，可能已被修改';
}

export function getVerifyActionConsequence(
  item: Pick<MiCloudVerifyItem, 'status' | 'suspectedCorrupted' | 'cloudDeleted'>,
  action: RowActionChoice,
): string {
  if (item.status === 'unreadable') {
    return '当前不可自动处理，请检查权限或磁盘后重新校验';
  }
  if (item.cloudDeleted) {
    return action === 'forget'
      ? '移除记录将仅从同步账本删除该条目，保留本地文件'
      : '跳过将保留本地文件与当前记录，也可勾选移除记录';
  }
  if (item.status === 'missing') {
    return action === 'redownload'
      ? '补拉将从云端重新下载到原目录'
      : '跳过将暂不下载，本地保持缺失状态';
  }
  if (action === 'overwrite') {
    return item.suspectedCorrupted
      ? '覆盖重下将替换当前损坏文件'
      : '覆盖重下将用云端版本替换本地文件';
  }
  if (action === 'copy') {
    return '另存副本将保留本地文件，并将云端版本保存为副本';
  }
  return '跳过将保留本地文件不变，也可改为另存副本';
}

export function sanitizeVerifyErrorMessage(
  rawError: string | undefined,
  item?: Pick<MiCloudVerifyItem, 'cloudDeleted' | 'status'>,
): string {
  const raw = (rawError ?? '').trim();
  if (!raw) return '';
  if (item?.cloudDeleted && /^(?:云端录音|云端文件)已删除/.test(raw)) return '';
  return raw
    .replace(/^(云端(?:录音|文件)已删除)[（(](?:50202|50050)[）)]/, '$1')
    .replace(/^(下载失败)[（(]\d{4,6}[）)]/, '$1');
}

export function getVerifyRemainingAnomalyCount(
  report: Pick<MiCloudVerifySummary, 'missingCount' | 'mismatchCount' | 'unreadableCount'> | null | undefined,
): number {
  if (!report) return 0;
  return (
    Math.max(0, report.missingCount || 0) +
    Math.max(0, report.mismatchCount || 0) +
    Math.max(0, report.unreadableCount || 0)
  );
}

export function resolveVerifyEmptySummary(
  report: Pick<
    MiCloudVerifySummary,
    'totalChecked' | 'missingCount' | 'mismatchCount' | 'unreadableCount' | 'prunedDeletedCount' | 'truncated'
  >,
  pendingFailedCount: number,
): { tone: 'warn' | 'info'; text: string } {
  const remainingAnomalies = getVerifyRemainingAnomalyCount(report);
  if (remainingAnomalies > 0) {
    return {
      tone: 'warn',
      text: report.truncated
        ? `当前校验报告仍有 ${remainingAnomalies} 项异常，但受明细截断限制当前批次已无更多可展示条目；请点击上方「重新校验」刷新报告后再继续处理。`
        : `当前校验报告仍有 ${remainingAnomalies} 项异常，但当前未返回可展示明细；请点击上方「重新校验」刷新报告。`,
    };
  }
  const prunedSuffix =
    (report.prunedDeletedCount ?? 0) > 0
      ? `（已清理 ${report.prunedDeletedCount} 条云端已删除的失效记录）`
      : '';
  if (pendingFailedCount > 0) {
    return {
      tone: 'info',
      text: `共检查 ${report.totalChecked} 个已同步文件，已同步部分均通过校验${prunedSuffix}；但该任务仍有 ${pendingFailedCount} 个备份失败项待处理，请点击上方「查看任务失败项 (${pendingFailedCount})」继续处理。`,
    };
  }
  return {
    tone: 'info',
    text: `共检查 ${report.totalChecked} 个已同步文件，全部完好无异常${prunedSuffix}。`,
  };
}

export function formatRepairFeedbackMessage(params: {
  taskName: string;
  submittedCount: number;
  allForget: boolean;
  mixedActions?: boolean;
  resp: { queued?: boolean; alreadyRunning?: boolean; alreadyQueued?: boolean };
}): string {
  const { taskName, submittedCount, allForget, mixedActions = false, resp } = params;
  if (resp.queued === false) {
    return formatVerifyEnqueueNotice(taskName, '', resp);
  }
  const queueLabel = allForget ? '清理队列' : mixedActions ? '处理队列' : '补拉队列';
  return `已将本次所选 ${submittedCount} 项加入${queueLabel}，处理完成后将自动刷新校验报告。`;
}

export interface VerifyModalProps {
  task: MiCloudTaskSummary | null;
  latestVerifyRunMarker?: string;
  triggerElementId?: string;
  initialReport?: MiCloudVerifyReport | null;
  onClose: () => void;
  onLocateTask?: () => void;
  onOpenFailedItems?: (task: MiCloudTaskSummary) => void;
  onActionSubmitted: (msg: string) => void;
}

function buildInitialVerifyActions(nextReport: MiCloudVerifyReport | null): Record<string, RowActionChoice> {
  const next: Record<string, RowActionChoice> = {};
  for (const item of nextReport?.items ?? []) {
    if (item.cloudDeleted || item.status === 'unreadable') {
      next[item.itemId] = 'skip';
    } else {
      next[item.itemId] = item.defaultAction;
    }
  }
  return next;
}

export function VerifyModal({
  task,
  latestVerifyRunMarker = '',
  triggerElementId,
  initialReport = null,
  onClose,
  onLocateTask,
  onOpenFailedItems,
  onActionSubmitted,
}: VerifyModalProps) {
  const [mode, setMode] = useState<MiCloudVerifyMode>('quick');
  const [report, setReport] = useState<MiCloudVerifyReport | null>(initialReport);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [errorSeq, setErrorSeq] = useState(0);
  const [actions, setActions] = useState<Record<string, RowActionChoice>>(() =>
    buildInitialVerifyActions(initialReport),
  );
  const [lastRepairFeedback, setLastRepairFeedback] = useState('');
  const [compactVerify, setCompactVerify] = useState(
    () =>
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(max-width: 640px)').matches,
  );

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const mq = window.matchMedia('(max-width: 640px)');
    const update = () => setCompactVerify(mq.matches);
    update();
    if (typeof mq.addEventListener === 'function') {
      mq.addEventListener('change', update);
      return () => {
        if (typeof mq.removeEventListener === 'function') mq.removeEventListener('change', update);
      };
    }
    if (typeof mq.addListener === 'function') {
      mq.addListener(update);
      return () => {
        if (typeof mq.removeListener === 'function') mq.removeListener(update);
      };
    }
    return undefined;
  }, []);

  const showError = useCallback((msg: string) => {
    setError(msg);
    setErrorSeq((s) => s + 1);
  }, []);

  const requestSeqRef = useRef(0);
  const prevTriggerRef = useRef<VerifyReloadTrigger>({
    taskId: '',
    runtimeState: 'idle',
    summaryKey: 'none',
    latestVerifyRunMarker: '',
  });
  const taskId = task?.id ?? '';
  const runtimeState = task?.runtimeState ?? 'idle';
  const summaryKey = getVerifySummaryFingerprint(task?.lastVerifySummary);
  const progress = task?.progress ?? null;
  const isBusyPhase =
    runtimeState !== 'idle' && (progress?.phase === 'verifying' || progress?.phase === 'repairing');

  const hydrateActions = useCallback((nextReport: MiCloudVerifyReport | null) => {
    setActions(buildInitialVerifyActions(nextReport));
  }, []);

  const loadReport = useCallback(async (tid: string) => {
    if (!tid) return;
    const seq = ++requestSeqRef.current;
    setLoading(true);
    setError('');
    try {
      const resp = await mcbGet<{ report: MiCloudVerifyReport | null }>(
        `tasks/verify-report?taskId=${encodeURIComponent(tid)}`,
      );
      if (seq !== requestSeqRef.current) return;
      setReport(resp.report ?? null);
      hydrateActions(resp.report ?? null);
    } catch (e) {
      if (seq !== requestSeqRef.current) return;
      showError(e instanceof Error ? e.message : '读取校验报告失败');
    } finally {
      if (seq === requestSeqRef.current) {
        setLoading(false);
      }
    }
  }, [hydrateActions, showError]);

  useEffect(() => {
    const nextTrigger: VerifyReloadTrigger = { taskId, runtimeState, summaryKey, latestVerifyRunMarker };
    const prevTrigger = prevTriggerRef.current;
    prevTriggerRef.current = nextTrigger;
    if (!taskId) {
      requestSeqRef.current += 1;
      setReport(null);
      setActions({});
      setError('');
      setLastRepairFeedback('');
      setLoading(false);
      return;
    }
    if (prevTrigger.taskId !== nextTrigger.taskId) {
      setLastRepairFeedback('');
    }
    if (shouldReloadVerifyReport(prevTrigger, nextTrigger)) {
      setLastRepairFeedback('');
      void loadReport(taskId);
    }
  }, [taskId, runtimeState, summaryKey, latestVerifyRunMarker, loadReport]);

  const counts = useMemo<RepairActionCounts>(() => {
    let redownload = 0;
    let overwrite = 0;
    let copy = 0;
    let forget = 0;
    for (const item of report?.items ?? []) {
      if (item.status === 'unreadable') continue;
      const act = actions[item.itemId] ?? 'skip';
      if (act === 'redownload') redownload += 1;
      else if (act === 'overwrite') overwrite += 1;
      else if (act === 'copy') copy += 1;
      else if (act === 'forget') forget += 1;
    }
    return { redownload, overwrite, copy, forget, total: redownload + overwrite + copy + forget };
  }, [report, actions]);

  const actionCopy = useMemo(() => resolveRepairActionCopy(counts), [counts]);

  const handleStartVerify = async () => {
    if (!task || busy) return;
    setBusy(true);
    setError('');
    setLastRepairFeedback('');
    try {
      const resp = await mcbPost<{ queued?: boolean; alreadyRunning?: boolean; alreadyQueued?: boolean }>(
        'tasks/verify',
        { taskId: task.id, mode },
      );
      onActionSubmitted(
        formatVerifyEnqueueNotice(
          task.name,
          `已将「${task.name}」加入${mode === 'deep' ? '深度' : '快速'}校验队列`,
          resp,
        ),
      );
    } catch (e) {
      showError(e instanceof Error ? e.message : '发起校验失败');
    } finally {
      setBusy(false);
    }
  };

  const handleStop = async () => {
    if (!task || busy) return;
    setBusy(true);
    setError('');
    try {
      await mcbPost('tasks/stop', { taskId: task.id });
      onActionSubmitted(`已请求停止「${task.name}」当前操作`);
    } catch (e) {
      showError(e instanceof Error ? e.message : '停止操作失败');
    } finally {
      setBusy(false);
    }
  };

  const handleStartRepair = async () => {
    if (!task || busy || counts.total === 0) return;
    const actionableItems = (report?.items ?? []).filter((item) => item.status !== 'unreadable');
    const payloadActions = actionableItems
      .map((item) => ({ itemId: item.itemId, action: actions[item.itemId] ?? 'skip' }))
      .filter((entry): entry is { itemId: string; action: MiCloudRepairAction } => {
        if (entry.action === 'skip') return false;
        return true;
      });
    if (payloadActions.length === 0) return;
    const allForget = counts.total > 0 && counts.forget === counts.total;
    const mixedActions = counts.forget > 0 && counts.forget < counts.total;
    setBusy(true);
    setError('');
    try {
      const resp = await mcbPost<{ queued?: boolean; alreadyRunning?: boolean; alreadyQueued?: boolean }>(
        'tasks/repair',
        { taskId: task.id, actions: payloadActions },
      );
      setLastRepairFeedback(
        formatRepairFeedbackMessage({
          taskName: task.name,
          submittedCount: payloadActions.length,
          allForget,
          mixedActions,
          resp,
        }),
      );
      onActionSubmitted(
        formatVerifyEnqueueNotice(
          task.name,
          actionCopy.queuedNotice,
          resp,
        ),
      );
    } catch (e) {
      showError(e instanceof Error ? e.message : actionCopy.errorFallback);
    } finally {
      setBusy(false);
    }
  };

  const setBulkMissing = (checked: boolean) => {
    setActions((prev) => {
      const next = { ...prev };
      for (const item of report?.items ?? []) {
        if (item.status === 'missing' && !item.cloudDeleted) {
          next[item.itemId] = checked ? 'redownload' : 'skip';
        }
      }
      return next;
    });
  };

  const setBulkForget = (checked: boolean) => {
    setActions((prev) => {
      const next = { ...prev };
      for (const item of report?.items ?? []) {
        if (item.cloudDeleted && item.status !== 'unreadable') {
          next[item.itemId] = checked ? 'forget' : 'skip';
        }
      }
      return next;
    });
  };

  const setBulkSuspected = () => {
    setActions((prev) => {
      const next = { ...prev };
      for (const item of report?.items ?? []) {
        if (item.suspectedCorrupted && !item.cloudDeleted) {
          next[item.itemId] = 'overwrite';
        }
      }
      return next;
    });
  };

  const items = report?.items ?? [];
  const hasCloudDeleted = items.some((item) => Boolean(item.cloudDeleted) && item.status !== 'unreadable');
  const pendingFailedCount = task?.failedCount ?? 0;
  const remainingAnomalyCount = getVerifyRemainingAnomalyCount(report);
  const displayRemainingCount = Math.max(remainingAnomalyCount, items.length);
  const emptySummary = report ? resolveVerifyEmptySummary(report, pendingFailedCount) : null;

  const renderItemAction = (item: MiCloudVerifyItem, curAction: RowActionChoice) => {
    if (item.status === 'unreadable') {
      return <span className="mcb-card-sub">不可处理</span>;
    }
    if (item.cloudDeleted) {
      return (
        <HyperGlassCheckbox
          checked={curAction === 'forget'}
          onChange={(checked) =>
            setActions((prev) => ({
              ...prev,
              [item.itemId]: checked ? 'forget' : 'skip',
            }))
          }
          label="移除记录"
          ariaLabel={`移除「${item.fileName}」记录`}
        />
      );
    }
    if (item.status === 'missing') {
      return (
        <HyperGlassCheckbox
          checked={curAction === 'redownload'}
          onChange={(checked) =>
            setActions((prev) => ({
              ...prev,
              [item.itemId]: checked ? 'redownload' : 'skip',
            }))
          }
          label="补拉"
          ariaLabel={`补拉「${item.fileName}」`}
        />
      );
    }
    return (
      <AdaptivePicker
        sheetTitle={`选择「${item.fileName}」处理方式`}
        variant="wheel"
        options={MISMATCH_ACTION_OPTIONS}
        value={curAction}
        onChange={(v) =>
          setActions((prev) => ({
            ...prev,
            [item.itemId]: v,
          }))
        }
      />
    );
  };

  const renderItemFileDetails = (
    item: MiCloudVerifyItem,
    causeText: string,
    consequenceText: string,
    sanitizedError: string,
  ) => (
    <div className="mcb-verify-file">
      <strong>{item.fileName}</strong>
      <span className="mcb-card-sub">{item.relPath}</span>
      <span className="mcb-verify-guidance" data-testid={`mcb-verify-guidance-${item.itemId}`}>
        原因：{causeText} · {consequenceText}
      </span>
      {sanitizedError ? <span className="mcb-field-error">{sanitizedError}</span> : null}
    </div>
  );

  const failedItemsBridge =
    task && pendingFailedCount > 0 ? (
      <div className="mcb-verify-failed-bridge" data-testid="mcb-verify-failed-bridge">
        <p className="mcb-verify-failed-bridge-text">
          此任务另有 {pendingFailedCount} 个备份失败项待处理（校验仅检查已同步文件）
        </p>
        {onOpenFailedItems ? (
          <button
            type="button"
            className="hg-btn hg-btn-sm mcb-verify-failed-bridge-btn"
            disabled={busy}
            onClick={() => onOpenFailedItems(task)}
            data-testid="mcb-verify-open-failed-btn"
          >
            查看任务失败项 ({pendingFailedCount})
          </button>
        ) : null}
      </div>
    ) : null;

  return (
    <HyperGlassModal
      isOpen={Boolean(task)}
      modalId="mcb-verify-modal"
      size="wide"
      title={`本地完整性校验：${task?.name || ''}`}
      subtitle="默认不自动覆盖本地已有文件；请核对本地与云端大小后手动确认补拉。"
      triggerElementId={triggerElementId ?? (task ? `mcb-verify-btn-${task.id}` : undefined)}
      closeDisabled={busy}
      onClose={onClose}
      dialogTestId="mcb-verify-dialog"
      footer={
        <div className="mcb-modal-footer-stack">
          {error ? (
            <div
              key={errorSeq}
              role="alert"
              className="hg-modal-danger-box mcb-footer-alert is-attention-highlight"
              data-testid="mcb-verify-error"
            >
              <ScrollableRegion as="p" label="错误详情" className="mcb-footer-alert-text">
                {error}
              </ScrollableRegion>
            </div>
          ) : null}
          <div className="mcb-modal-footer-actions mcb-modal-footer-actions-split">
            <span className="mcb-field-hint hg-tabular-nums">
              {counts.total === 0
                ? actionCopy.emptyHint
                : counts.forget === counts.total
                  ? `待执行：移除记录 ${counts.forget}`
                  : `待执行：补拉 ${counts.redownload} / 覆盖 ${counts.overwrite} / 另存副本 ${counts.copy}${
                      counts.forget > 0 ? ` / 移除记录 ${counts.forget}` : ''
                    }`}
            </span>
            <div className="mcb-field-row">
              {onLocateTask ? (
                <button
                  type="button"
                  className="hg-btn"
                  disabled={busy}
                  onClick={onLocateTask}
                  data-testid="mcb-verify-locate-task-btn"
                >
                  返回原任务
                </button>
              ) : null}
              <button type="button" className="hg-btn" onClick={onClose} disabled={busy}>
                关闭
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={busy || runtimeState !== 'idle' || counts.total === 0}
                onClick={() => void handleStartRepair()}
                data-testid="mcb-repair-submit-btn"
              >
                {actionCopy.submitLabel}
              </button>
            </div>
          </div>
        </div>
      }
    >
      <div className="mcb-form-stack">

        <div className="mcb-field-row">
          <div className="mcb-field mcb-grow">
            <AdaptivePicker
              sheetTitle="选择校验档位"
              variant="wheel"
              options={VERIFY_MODE_OPTIONS}
              value={mode}
              onChange={(v) => setMode(v)}
              disabled={runtimeState !== 'idle'}
            />
          </div>
          {isBusyPhase ? (
            <button type="button" className="hg-btn" onClick={() => void handleStop()} disabled={busy}>
              停止
            </button>
          ) : (
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => void handleStartVerify()}
              disabled={busy || runtimeState !== 'idle'}
              data-testid="mcb-verify-start-btn"
            >
              {report ? '重新校验' : '开始校验'}
            </button>
          )}
        </div>

        {runtimeState !== 'idle' ? (
          <div className="mcb-form-stack" style={{ gap: 6 }}>
            {typeof progress?.percent === 'number' && Number.isFinite(progress.percent) ? (
              <ProgressBar
                ariaLabel={`${task?.name || ''} 校验进度`}
                spec={{ kind: 'task', percent: progress.percent, phase: 'running' }}
              />
            ) : (
              <div className="hg-op-indeterminate-track" role="progressbar" aria-label="校验或补拉进行中">
                <div className="hg-op-indeterminate-bar" />
              </div>
            )}
            <span className="mcb-card-sub">
              {progress?.phase === 'verifying'
                ? `正在校验：${progress.currentFile || '扫描中…'}`
                : progress?.phase === 'repairing'
                  ? `正在补拉：${progress.currentFile || '准备中…'}`
                  : '任务排队或执行中，完成后将自动刷新结果…'}
              {typeof progress?.totalItems === 'number' && progress.totalItems > 0
                ? `（${progress.processed ?? 0}/${progress.totalItems}）`
                : ''}
            </span>
          </div>
        ) : null}

        {loading && !report ? (
          <p className="mcb-field-hint">正在读取上次校验报告…</p>
        ) : !report ? (
          <>
            {failedItemsBridge}
            <p className="mcb-field-hint">
              尚未对此任务执行过完整性校验。点击「开始校验」即可比对本地文件与同步账本（快速校验对机械盘友好，深度校验会逐文件重算 SHA-1）。
            </p>
          </>
        ) : (
          <>
            <div className="mcb-verify-summary">
              <span className="mcb-badge mcb-badge-neutral">{report.mode === 'deep' ? '深度校验' : '快速校验'}</span>
              <span className="mcb-badge mcb-badge-success">正常 {report.okCount}</span>
              <span className={`mcb-badge ${report.missingCount > 0 ? 'mcb-badge-danger' : 'mcb-badge-neutral'}`}>
                缺失 {report.missingCount}
              </span>
              <span className={`mcb-badge ${report.mismatchCount > 0 ? 'mcb-badge-warning' : 'mcb-badge-neutral'}`}>
                不匹配 {report.mismatchCount}（疑似损坏 {report.suspectedCorruptedCount}）
              </span>
              {report.unreadableCount > 0 ? (
                <span className="mcb-badge mcb-badge-warning">无法读取 {report.unreadableCount}</span>
              ) : null}
              {(report.prunedDeletedCount ?? 0) > 0 ? (
                <span className="mcb-badge mcb-badge-neutral">已清理失效记录 {report.prunedDeletedCount}</span>
              ) : null}
              <span className="mcb-card-sub hg-tabular-nums">校验时间：{formatTimestamp(report.checkedAt)}</span>
            </div>

            {failedItemsBridge}

            {lastRepairFeedback ? (
              <div
                role="status"
                className="mcb-verify-status-banner"
                data-testid="mcb-verify-repair-feedback"
              >
                {lastRepairFeedback}
              </div>
            ) : items.length > 0 ? (
              <div className="mcb-verify-status-banner mcb-verify-status-tip" data-testid="mcb-verify-report-tip">
                {counts.total === 0
                  ? `当前校验报告仍有 ${displayRemainingCount} 项异常待处理；未勾选处理方式时下方按钮将保持禁用，「跳过」项会保留本地文件不变。`
                  : `当前校验报告共有 ${displayRemainingCount} 项异常；本地缺失与疑似损坏项已默认勾选，「跳过」项会保留本地文件不变。`}
              </div>
            ) : null}

            {report.truncated && items.length > 0 ? (
              <p className="hg-modal-warn-box" style={{ margin: 0 }}>
                异常文件超过 2000 项，当前仅展示前 2000 项明细；建议先修复当前批次后再次校验。
              </p>
            ) : null}

            {items.length === 0 && emptySummary ? (
              <p
                className={emptySummary.tone === 'warn' ? 'hg-modal-warn-box' : 'hg-modal-info-box'}
                style={{ margin: 0 }}
                data-testid="mcb-verify-empty-summary"
              >
                {emptySummary.text}
              </p>
            ) : (
              <>
                <div className="mcb-field-row">
                  <button type="button" className="hg-btn hg-btn-sm" onClick={() => setBulkMissing(true)}>
                    全选缺失项
                  </button>
                  <button type="button" className="hg-btn hg-btn-sm" onClick={() => setBulkMissing(false)}>
                    取消缺失项
                  </button>
                  {hasCloudDeleted ? (
                    <>
                      <button type="button" className="hg-btn hg-btn-sm" onClick={() => setBulkForget(true)}>
                        全选移除记录
                      </button>
                      <button type="button" className="hg-btn hg-btn-sm" onClick={() => setBulkForget(false)}>
                        取消移除记录
                      </button>
                    </>
                  ) : null}
                  {report.suspectedCorruptedCount > 0 ? (
                    <button type="button" className="hg-btn hg-btn-sm" onClick={setBulkSuspected}>
                      勾选全部疑似损坏（覆盖）
                    </button>
                  ) : null}
                </div>

                {compactVerify ? (
                  <ul
                    className="mcb-verify-list"
                    aria-label="备份文件校验结果"
                    data-testid="mcb-verify-table"
                  >
                    {items.map((item) => {
                      const meta = statusLabel(item);
                      const curAction = actions[item.itemId] ?? 'skip';
                      const causeText = getVerifyCauseGuidance(item);
                      const consequenceText = getVerifyActionConsequence(item, curAction);
                      const sanitizedError = sanitizeVerifyErrorMessage(item.error, item);
                      return (
                        <li
                          key={item.itemId}
                          className="mcb-verify-card"
                          data-testid={`mcb-verify-row-${item.itemId}`}
                        >
                          <div className="mcb-verify-card-file">
                            {renderItemFileDetails(item, causeText, consequenceText, sanitizedError)}
                          </div>
                          <div className="mcb-verify-card-status">
                            <span className={`mcb-badge mcb-badge-${meta.tone}`}>{meta.text}</span>
                          </div>
                          <dl className="mcb-verify-card-sizes">
                            <div className="mcb-verify-card-size">
                              <dt>本地大小</dt>
                              <dd className="hg-tabular-nums">
                                {item.actualSize === null ? '—' : formatBytes(item.actualSize)}
                              </dd>
                            </div>
                            <div className="mcb-verify-card-size">
                              <dt>云端大小</dt>
                              <dd className="hg-tabular-nums">{formatBytes(item.expectedSize)}</dd>
                            </div>
                          </dl>
                          <div className="mcb-verify-card-action">
                            {renderItemAction(item, curAction)}
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                ) : (
                  <div className="mcb-table-wrap mcb-verify-table-wrap">
                    <table className="mcb-table mcb-verify-table" data-testid="mcb-verify-table">
                      <caption className="hg-sr-only">备份文件校验结果</caption>
                      <thead>
                        <tr>
                          <th scope="col">处理方式</th>
                          <th scope="col">文件</th>
                          <th scope="col">状态</th>
                          <th scope="col">本地大小</th>
                          <th scope="col">云端大小</th>
                        </tr>
                      </thead>
                      <tbody>
                        {items.map((item) => {
                          const meta = statusLabel(item);
                          const curAction = actions[item.itemId] ?? 'skip';
                          const causeText = getVerifyCauseGuidance(item);
                          const consequenceText = getVerifyActionConsequence(item, curAction);
                          const sanitizedError = sanitizeVerifyErrorMessage(item.error, item);
                          return (
                            <tr key={item.itemId} data-testid={`mcb-verify-row-${item.itemId}`}>
                              <td className="mcb-verify-col-action" style={{ minWidth: 120 }}>
                                {renderItemAction(item, curAction)}
                              </td>
                              <th scope="row" className="mcb-verify-col-file">
                                {renderItemFileDetails(item, causeText, consequenceText, sanitizedError)}
                              </th>
                              <td className="mcb-verify-col-status">
                                <span className={`mcb-badge mcb-badge-${meta.tone}`}>{meta.text}</span>
                              </td>
                              <td className="mcb-verify-col-local hg-tabular-nums">
                                {item.actualSize === null ? '—' : formatBytes(item.actualSize)}
                              </td>
                              <td className="mcb-verify-col-cloud hg-tabular-nums">
                                {formatBytes(item.expectedSize)}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
              </>
            )}
          </>
        )}
      </div>
    </HyperGlassModal>
  );
}
