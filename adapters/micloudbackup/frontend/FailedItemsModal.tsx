import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import './FailedItemsModal.css';
import { ScrollableRegion } from '../../../frontend/src/components/ScrollableRegion';
import { focusIfLost, hasOpenTransientModalLayer } from '../../../frontend/src/components/useModalKeyboardFocus';
import { mcbGet, mcbPost } from './client';
import { formatFailedItemRecoveryHint } from './recoveryGuidance';
import {
  formatTimestamp,
  type MiCloudFailedItem,
  type MiCloudTaskSummary,
  type MiCloudRebuildDecision,
} from './types';

function escapeSelectorValue(value: string): string {
  return typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
    ? CSS.escape(value)
    : value.replace(/["\\]/g, '\\$&');
}

export function restoreFailedModalFallbackFocus(
  scope: (HTMLElement & { getRootNode?: () => Node }) | null,
  taskId: string,
  options?: {
    runId?: string | null;
    triggerElementId?: string | null;
  },
): boolean {
  if (!scope) return false;
  const root = scope.getRootNode?.() as (Document | ShadowRoot | Node) | undefined;
  const rootHasDialog =
    root && 'querySelector' in root && typeof root.querySelector === 'function'
      ? Boolean(root.querySelector('[role="dialog"][aria-modal="true"]'))
      : false;
  const docHasDialog =
    typeof document !== 'undefined' && typeof document.querySelector === 'function'
      ? Boolean(document.querySelector('[role="dialog"][aria-modal="true"]'))
      : false;
  if (hasOpenTransientModalLayer() || rootHasDialog || docHasDialog) {
    return false;
  }
  if (options?.runId) {
    const escapedRunId = escapeSelectorValue(options.runId);
    const originButton = options.triggerElementId
      ? scope.querySelector<HTMLElement>(`#${escapeSelectorValue(options.triggerElementId)}:not(:disabled)`)
      : null;
    const locateTaskButton = scope.querySelector<HTMLElement>(
      `[data-testid="mcb-run-locate-btn-${escapedRunId}"]:not(:disabled)`,
    );
    const runTarget = originButton ?? locateTaskButton;
    if (runTarget) {
      focusIfLost(runTarget);
      return true;
    }
  }
  const card = scope.querySelector<HTMLElement>(`[data-testid="mcb-task-card-${taskId}"]`);
  if (!card) return false;
  const target =
    card.querySelector<HTMLElement>(`#mcb-failed-btn-${taskId}:not(:disabled)`) ??
    card.querySelector<HTMLElement>(`#mcb-run-task-${taskId}:not(:disabled)`) ??
    card.querySelector<HTMLElement>('button:not(:disabled), [href], [tabindex]:not([tabindex="-1"])');
  if (!target) return false;
  focusIfLost(target);
  return true;
}

const CHOICES: { value: MiCloudRebuildDecision; label: string }[] = [
  { value: 'keep_cloud', label: '覆盖为云端版本' },
  { value: 'keep_local', label: '保留本地版本' },
  { value: 'keep_both', label: '保留两者' },
];

export function isRebuildConflict(item: MiCloudFailedItem) {
  return item.isRebuildConflict === true ||
    ['REBUILD_CONFLICT', 'REBUILD_TYPE_CONFLICT', 'REBUILD_UNKNOWN_DIGEST'].includes(item.errorCode);
}

function allowedChoices(item: MiCloudFailedItem): MiCloudRebuildDecision[] {
  return item.allowedDecisions ?? ['keep_local'];
}

export function buildConflictRequest(
  taskId: string, items: readonly MiCloudFailedItem[], conflictCount: number,
  defaultAction: MiCloudRebuildDecision | '', overrides: ReadonlyMap<string, MiCloudRebuildDecision>,
) {
  if (!taskId || conflictCount <= 0) return null;
  const actions: { itemId: string; action: MiCloudRebuildDecision }[] = [];
  for (const item of items) {
    if (!isRebuildConflict(item)) continue;
    const override = overrides.get(item.itemId);
    const action = override || defaultAction;
    if (!action) continue;
    if (!allowedChoices(item).includes(action)) return null;
    if (override) actions.push({ itemId: item.itemId, action: override });
  }
  if (!defaultAction && !actions.length) return null;
  return { taskId, ...(defaultAction ? { defaultAction } : {}), actions };
}

interface FailedResponse {
  items: MiCloudFailedItem[];
  conflictCount?: number;
  ordinaryCount?: number;
  offset?: number;
  nextOffset?: number | null;
}

function FailedRow({ item, showRecoveryGuidance = true }: { item: MiCloudFailedItem; showRecoveryGuidance?: boolean }) {
  return <>
    <strong>{item.fileName}</strong>
    {item.relPath && item.relPath !== item.fileName ? <span>{item.relPath}</span> : null}
    <span>错误：{item.errorCode} · {item.errorMessage}</span>
    {showRecoveryGuidance ? (
      <p className="mcb-failed-recovery-hint" data-testid="mcb-failed-recovery-hint">
        {formatFailedItemRecoveryHint(item.errorCode)}
      </p>
    ) : null}
    <span className="mcb-card-sub">已重试 {item.attempts} 次 · 更新于 {formatTimestamp(item.updatedAt)}</span>
  </>;
}

export function FailedItemsModal({
  task,
  onClose,
  onSubmitted,
  onLocateTask,
  triggerElementId,
  initialSnapshot,
  initialDefaultAction = '',
  initialOverrides,
}: {
  task: MiCloudTaskSummary;
  onClose: () => void;
  onSubmitted: (message: string) => void;
  onLocateTask?: () => void;
  triggerElementId?: string;
  initialSnapshot?: FailedResponse;
  initialDefaultAction?: MiCloudRebuildDecision | '';
  initialOverrides?: ReadonlyMap<string, MiCloudRebuildDecision>;
}) {
  const conflictErrorIdPrefix = useId();
  const [offset, setOffset] = useState(0);
  const [knownConflicts, setKnownConflicts] = useState<Map<string, MiCloudFailedItem>>(() => {
    const initial = new Map<string, MiCloudFailedItem>();
    for (const item of initialSnapshot?.items ?? []) {
      if (isRebuildConflict(item)) initial.set(item.itemId, item);
    }
    return initial;
  });
  const [loading, setLoading] = useState(() => !initialSnapshot);
  const [snapshot, setSnapshot] = useState<FailedResponse | null>(() => initialSnapshot ?? null);
  const [error, setError] = useState('');
  const [errorSeq, setErrorSeq] = useState(0);
  const [busy, setBusy] = useState(false);
  const [confirmingClear, setConfirmingClear] = useState(false);
  const clearButtonRef = useRef<HTMLButtonElement | null>(null);
  const clearCancelButtonRef = useRef<HTMLButtonElement | null>(null);
  const request = useRef(false);
  const [defaultAction, setDefaultAction] = useState<MiCloudRebuildDecision | ''>(initialDefaultAction);
  const [overrides, setOverrides] = useState<Map<string, MiCloudRebuildDecision>>(
    () => new Map(initialOverrides),
  );

  function showError(message: string) {
    setError(message);
    setErrorSeq(seq => seq + 1);
  }

  useEffect(() => {
    setOffset(0);
    setDefaultAction('');
    setOverrides(new Map());
    setKnownConflicts(new Map());
    setConfirmingClear(false);
  }, [task.id, task.runtimeState]);

  useEffect(() => {
    const ctrl = new AbortController();
    setLoading(true);
    setSnapshot(null);
    setError('');
    setConfirmingClear(false);
    void mcbGet<FailedResponse>(`tasks/failed?taskId=${encodeURIComponent(task.id)}&offset=${offset}`, ctrl.signal)
      .then(response => {
        if (ctrl.signal.aborted) return;
        setSnapshot(response);
        setKnownConflicts(previous => {
          const next = new Map(previous);
          for (const item of response.items) {
            if (isRebuildConflict(item)) next.set(item.itemId, item);
          }
          return next;
        });
      })
      .catch(e => { if (!ctrl.signal.aborted) showError(e instanceof Error ? e.message : '读取失败项列表出错'); })
      .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    return () => ctrl.abort();
  }, [task.id, task.runtimeState, offset]);

  const items = snapshot?.items ?? [];
  const conflicts = items.filter(isRebuildConflict);
  const ordinary = items.filter(item => !isRebuildConflict(item));
  const conflictCount = snapshot?.conflictCount ?? conflicts.length;
  const ordinaryCount = snapshot?.ordinaryCount ?? ordinary.length;
  const requestBody = useMemo(() => buildConflictRequest(task.id, [...knownConflicts.values()], conflictCount, defaultAction, overrides),
    [task.id, knownConflicts, conflictCount, defaultAction, overrides]);
  const tooLarge = !!requestBody && new TextEncoder().encode(JSON.stringify(requestBody)).length > 65536;
  const disabled = busy || loading || task.runtimeState !== 'idle';
  const ordinaryActionDisabled = disabled || ordinaryCount === 0;
  const showOrdinaryActions = ordinaryCount > 0 || conflictCount === 0;
  const conflictDisabled = disabled || task.rebuildPending === true;

  useEffect(() => {
    if (confirmingClear && ordinaryCount > 0) {
      clearCancelButtonRef.current?.focus({ preventScroll: true });
    }
  }, [confirmingClear, ordinaryCount]);

  async function submit(path: string, body: unknown, message: string) {
    if (request.current || disabled || (path === 'tasks/resolve-conflicts' && conflictDisabled)) return;
    if ((path === 'tasks/clear-failed' || path === 'tasks/retry-failed') && ordinaryActionDisabled) return;
    request.current = true;
    setBusy(true);
    setError('');
    try {
      const result = await mcbPost<{
        cleared?: number;
        queued?: boolean;
        alreadyRunning?: boolean;
        alreadyQueued?: boolean;
      }>(path, body);
      if (path !== 'tasks/clear-failed' && result.queued !== true) {
        showError(result.alreadyRunning || result.alreadyQueued
          ? '任务已在执行或排队，本次处理未入队，请等待任务结束后重新确认。'
          : '服务端未确认本次处理已入队，请核对任务状态后重试。');
        return;
      }
      const submittedMessage = path === 'tasks/clear-failed'
        ? typeof result.cleared === 'number'
          ? result.cleared > 0
            ? `已清空 ${result.cleared} 条失败记录（未自动补拉或修复未备份文件）`
            : '当前没有可清空的普通失败记录'
          : message
        : message;
      setConfirmingClear(false);
      onSubmitted(submittedMessage);
    } catch (e) {
      showError(e instanceof Error ? e.message : '提交失败项处理请求失败');
    } finally {
      request.current = false;
      setBusy(false);
    }
  }

  return (
    <HyperGlassModal
      isOpen modalId="mcb-failed-modal" closeDisabled={busy}
      title={`失败文件列表：${task.name}`}
      onClose={() => {
        setConfirmingClear(false);
        onClose();
      }}
      triggerElementId={triggerElementId ?? `mcb-failed-btn-${task.id}`}
      footer={(
        <div className="mcb-modal-footer-stack">
          {error && <div key={errorSeq} role="alert" className="hg-modal-danger-box mcb-footer-alert is-attention-highlight"
            data-testid="mcb-failed-modal-error"><ScrollableRegion as="p" label="错误详情" className="mcb-footer-alert-text">{error}</ScrollableRegion></div>}
          {confirmingClear && ordinaryCount > 0 && (
            <div
              role="alert"
              className="hg-modal-danger-box mcb-failed-clear-confirm"
              data-testid="mcb-clear-failed-confirm"
            >
              <p className="mcb-failed-clear-confirm-text">
                清空后仅移除失败记录，不会自动补拉或修复未备份文件。
              </p>
              <div className="mcb-failed-clear-confirm-actions">
                <button
                  ref={clearCancelButtonRef}
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={busy}
                  onClick={() => {
                    setConfirmingClear(false);
                    if (clearButtonRef.current?.isConnected && !clearButtonRef.current.disabled) {
                      clearButtonRef.current.focus({ preventScroll: true });
                    }
                  }}
                  data-testid="mcb-clear-failed-cancel-btn"
                >
                  取消
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-danger"
                  disabled={ordinaryActionDisabled}
                  onClick={() => void submit('tasks/clear-failed', { taskId: task.id }, '已清空失败项记录（未自动修复文件）')}
                  data-testid="mcb-clear-failed-confirm-btn"
                >
                  确认清空（不会修复文件）
                </button>
              </div>
            </div>
          )}
          <div className="mcb-modal-footer-actions">
            {onLocateTask ? (
              <button
                type="button"
                className="hg-btn"
                disabled={busy}
                onClick={() => {
                  setConfirmingClear(false);
                  onLocateTask();
                }}
                data-testid="mcb-failed-locate-task-btn"
              >
                返回原任务
              </button>
            ) : null}
            {showOrdinaryActions && <>
              <button
                ref={clearButtonRef}
                type="button"
                className="hg-btn hg-btn-danger-subtle"
                disabled={ordinaryActionDisabled}
                aria-expanded={confirmingClear}
                onClick={() => {
                  setError('');
                  if (confirmingClear) {
                    clearCancelButtonRef.current?.focus({ preventScroll: true });
                  } else {
                    setConfirmingClear(true);
                  }
                }}
                data-testid="mcb-clear-failed-btn"
              >
                {conflictCount ? '清空普通失败项' : '清空列表'}
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={ordinaryActionDisabled || task.rebuildPending}
                onClick={() => {
                  setConfirmingClear(false);
                  void submit('tasks/retry-failed', { taskId: task.id }, '已将普通失败项加入重试队列');
                }}
                data-testid="mcb-retry-failed-btn"
              >
                {conflictCount ? '重试全部普通失败项' : '重试全部失败项'}
              </button>
            </>}
            {conflictCount > 0 && (
              <button type="button" className="hg-btn hg-btn-primary" disabled={conflictDisabled || !requestBody || tooLarge}
                onClick={() => requestBody && void submit('tasks/resolve-conflicts', requestBody, '已将冲突处理加入后台队列')}
                data-testid="mcb-resolve-conflicts-btn">应用冲突处理</button>
            )}
          </div>
        </div>
      )}
    >
      {loading ? <p>正在加载失败文件…</p> : !snapshot ? null : (
        <div className="mcb-form-stack">
          {task.runtimeState !== 'idle' && <p className="mcb-field-hint">任务正在执行或排队，完成后可处理失败项。</p>}
          {task.rebuildPending && <p className="mcb-field-hint">请先继续并完成初次重建，再处理冲突或重试普通失败项。</p>}
          {conflictCount > 0 && <section className="mcb-form-stack">
            <h3 className="mcb-section-heading">重建冲突项（{conflictCount}）</h3>
            <p className="mcb-field-hint">覆盖为云端版本前会备份旧文件；保留本地不会改写原文件；保留两者会另存云端副本。</p>
            <AdaptivePicker variant="dual-line" sheetTitle="批量处理全部重建冲突项" ariaLabel="批量处理全部重建冲突项"
              testId="mcb-rebuild-bulk-choice" value={defaultAction} disabled={conflictDisabled}
              options={[{ value: '' as const, label: '不批量处理，仅处理单项选择' }, ...CHOICES]} onChange={setDefaultAction} />
            <p className="mcb-field-hint">
              批量选择将应用于全部重建冲突项（包括未在列表中展示的项目），单项选择可覆盖批量方式。
            </p>
            {conflicts.length < conflictCount && (
              <p className="mcb-field-hint">当前页显示 {conflicts.length} / {conflictCount} 项，可翻页设置更多单项例外。</p>
            )}
            <div className="mcb-failed-list">
              {conflicts.map((item, index) => {
                const isRowInvalid = Boolean(
                  defaultAction && !allowedChoices(item).includes(overrides.get(item.itemId) || defaultAction),
                );
                const rowErrorId = `${conflictErrorIdPrefix}-conflict-error-${index}`;
                return (
                  <div key={item.itemId} className="mcb-failed-row" data-testid="mcb-rebuild-conflict-row">
                    <FailedRow item={item} showRecoveryGuidance={false} />
                    {item.anchorItemId && <span className="mcb-field-hint">
                      关联主文件：{knownConflicts.get(item.anchorItemId)?.relPath || item.anchorItemId}。若主文件也有冲突，两项须采用相同方式。
                    </span>}
                    {!!item.dependsOnItemIds?.length && <span className="mcb-field-hint">
                      选择「覆盖为云端版本」或「保留两者」时，请先处理仍有冲突的关联附件，或在本次一并选择。关联附件：
                      {item.dependsOnItemIds.map(id => knownConflicts.get(id)?.relPath || id).join('、')}。
                    </span>}
                    <AdaptivePicker variant="dual-line" sheetTitle="单项冲突处理方式"
                      ariaLabel={`${item.relPath || item.fileName} 的处理方式`} testId={`mcb-rebuild-choice-${item.itemId}`}
                      aria-invalid={isRowInvalid || undefined}
                      aria-describedby={isRowInvalid ? rowErrorId : undefined}
                      value={overrides.get(item.itemId) ?? ''} disabled={conflictDisabled}
                      options={[{ value: '' as const, label: defaultAction ? '使用批量选择' : '暂不处理' },
                        ...CHOICES.filter(choice => allowedChoices(item).includes(choice.value))]}
                      onChange={value => setOverrides(previous => {
                        const next = new Map(previous);
                        if (value) next.set(item.itemId, value);
                        else next.delete(item.itemId);
                        return next;
                      })} />
                    {isRowInvalid
                      ? <p id={rowErrorId} className="mcb-field-error">此项不支持当前批量选择，请指定单项处理方式。</p> : null}
                  </div>
                );
              })}
            </div>
            {overrides.size > 0 && <p className="mcb-field-hint">已选择 {overrides.size} 个单项处理方式（含其他页）。</p>}
            {defaultAction && !requestBody && <p role="alert" className="mcb-field-error">
              已查看的冲突中存在不支持当前批量选择的项目，请在各页设置对应的单项处理方式。
            </p>}
            {tooLarge && <p role="alert"  className="mcb-field-error">单次选择过多，请使用批量处理或分次处理。</p>}
          </section>}
          {ordinaryCount > 0 && (
            <section className="mcb-form-stack">
              <h3 className="mcb-section-heading">普通同步失败项（{ordinaryCount}）</h3>
              {ordinary.length < ordinaryCount && <p className="mcb-field-hint">当前页显示 {ordinary.length} / {ordinaryCount} 项。</p>}
              <div className="mcb-failed-list">
                {ordinary.map(item => <div key={item.itemId} className="mcb-failed-row"><FailedRow item={item} /></div>)}
              </div>
            </section>
          )}
          {(offset > 0 || snapshot.nextOffset != null) && (
            <div className="mcb-field-row">
              <span className="mcb-field-hint" role="status">
                当前页：{items.length ? `${offset + 1}–${offset + items.length}` : '无记录'} / {conflictCount + ordinaryCount}
              </span>
              <button type="button" className="hg-btn hg-btn-sm" disabled={busy || offset === 0}
                onClick={() => setOffset(Math.max(0, offset - 200))} data-testid="mcb-failed-prev">上一页</button>
              <button type="button" className="hg-btn hg-btn-sm" disabled={busy || snapshot.nextOffset == null}
                onClick={() => { if (snapshot.nextOffset != null) setOffset(snapshot.nextOffset); }} data-testid="mcb-failed-next">下一页</button>
            </div>
          )}
          {conflictCount === 0 && ordinaryCount === 0 && <p className="mcb-field-hint">当前没有失败文件。</p>}
        </div>
      )}
    </HyperGlassModal>
  );
}
