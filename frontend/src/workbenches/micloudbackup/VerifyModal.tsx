import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../../components/AdaptivePicker';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { ProgressBar } from '../../components/ProgressBar';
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

export interface VerifyModalProps {
  task: MiCloudTaskSummary | null;
  latestVerifyRunMarker?: string;
  onClose: () => void;
  onActionSubmitted: (msg: string) => void;
}

export function VerifyModal({
  task,
  latestVerifyRunMarker = '',
  onClose,
  onActionSubmitted,
}: VerifyModalProps) {
  const [mode, setMode] = useState<MiCloudVerifyMode>('quick');
  const [report, setReport] = useState<MiCloudVerifyReport | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [errorSeq, setErrorSeq] = useState(0);
  const [actions, setActions] = useState<Record<string, RowActionChoice>>({});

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
    const next: Record<string, RowActionChoice> = {};
    for (const item of nextReport?.items ?? []) {
      if (item.cloudDeleted || item.status === 'unreadable') {
        next[item.itemId] = 'skip';
      } else {
        next[item.itemId] = item.defaultAction;
      }
    }
    setActions(next);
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
      setLoading(false);
      return;
    }
    if (shouldReloadVerifyReport(prevTrigger, nextTrigger)) {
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
    const payloadActions = (report?.items ?? [])
      .filter((item) => item.status !== 'unreadable')
      .map((item) => ({ itemId: item.itemId, action: actions[item.itemId] ?? 'skip' }))
      .filter((entry): entry is { itemId: string; action: MiCloudRepairAction } => {
        if (entry.action === 'skip') return false;
        return true;
      });
    if (payloadActions.length === 0) return;
    setBusy(true);
    setError('');
    try {
      const resp = await mcbPost<{ queued?: boolean; alreadyRunning?: boolean; alreadyQueued?: boolean }>(
        'tasks/repair',
        { taskId: task.id, actions: payloadActions },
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

  return (
    <HyperGlassModal
      isOpen={Boolean(task)}
      modalId="mcb-verify-modal"
      size="wide"
      title={`本地完整性校验：${task?.name || ''}`}
      subtitle="默认不自动覆盖本地已有文件；请核对本地与云端大小后手动确认补拉。"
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
              <p className="mcb-footer-alert-text">{error}</p>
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
          <p className="mcb-field-hint">
            尚未对此任务执行过完整性校验。点击「开始校验」即可比对本地文件与同步账本（快速校验对机械盘友好，深度校验会逐文件重算 SHA-1）。
          </p>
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

            {report.truncated ? (
              <p className="hg-modal-warn-box" style={{ margin: 0 }}>
                异常文件超过 2000 项，当前仅展示前 2000 项明细；建议先修复当前批次后再次校验。
              </p>
            ) : null}

            {items.length === 0 ? (
              <p className="hg-modal-info-box" style={{ margin: 0 }}>
                共检查 {report.totalChecked} 个已同步文件，全部完好无异常
                {(report.prunedDeletedCount ?? 0) > 0
                  ? `（已清理 ${report.prunedDeletedCount} 条云端已删除的失效记录）`
                  : ''}
                。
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

                <div className="mcb-table-wrap mcb-verify-table-wrap">
                  <table className="mcb-table" data-testid="mcb-verify-table">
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
                        return (
                          <tr key={item.itemId} data-testid={`mcb-verify-row-${item.itemId}`}>
                            <td style={{ minWidth: 120 }}>
                              {item.status === 'unreadable' ? (
                                <span className="mcb-card-sub">不可处理</span>
                              ) : item.cloudDeleted ? (
                                <HyperGlassCheckbox
                                  checked={curAction === 'forget'}
                                  onChange={(checked) =>
                                    setActions((prev) => ({
                                      ...prev,
                                      [item.itemId]: checked ? 'forget' : 'skip',
                                    }))
                                  }
                                  label="移除记录"
                                />
                              ) : item.status === 'missing' ? (
                                <HyperGlassCheckbox
                                  checked={curAction === 'redownload'}
                                  onChange={(checked) =>
                                    setActions((prev) => ({
                                      ...prev,
                                      [item.itemId]: checked ? 'redownload' : 'skip',
                                    }))
                                  }
                                  label="补拉"
                                />
                              ) : (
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
                              )}
                            </td>
                            <td>
                              <div className="mcb-verify-file">
                                <strong>{item.fileName}</strong>
                                <span className="mcb-card-sub">{item.relPath}</span>
                                {item.error ? <span className="mcb-field-error">{item.error}</span> : null}
                              </div>
                            </td>
                            <td>
                              <span className={`mcb-badge mcb-badge-${meta.tone}`}>{meta.text}</span>
                            </td>
                            <td className="hg-tabular-nums">
                              {item.actualSize === null ? '—' : formatBytes(item.actualSize)}
                            </td>
                            <td className="hg-tabular-nums">{formatBytes(item.expectedSize)}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </>
            )}
          </>
        )}
      </div>
    </HyperGlassModal>
  );
}
