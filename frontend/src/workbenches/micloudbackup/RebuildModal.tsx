import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../../components/AdaptivePicker';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { focusIfLost } from '../../components/useModalKeyboardFocus';
import { ProgressBar } from '../../components/ProgressBar';
import { mcbGet, mcbPost, MiCloudApiError } from './client';
import {
  buildRebuildDecisions, copiedPrimaries, groupRebuildEntries, rebuildConfirmFits, isRebuildConflict, rebuildIsActive, rebuildMayCancel,
  REBUILD_DECISION_LABELS, REBUILD_STATUS_LABELS,
  type RebuildDecision, type RebuildGroup, type RebuildSnapshot,
} from './rebuildState';

interface Props {
  draft: Readonly<Record<string, unknown>>;
  privateDir?: string;
  accountLabel: string;
  onClose: () => void;
  onCompleted: (retainedCount?: number) => void;
}

function decisionLabel(choice: RebuildDecision | '' | undefined, fallback: string) {
  return choice ? REBUILD_DECISION_LABELS[choice] : fallback;
}

function GroupPaths({ group, copied, overrides, disabled, onOverride }: {
  group: RebuildGroup; copied: ReadonlySet<string>; overrides: ReadonlyMap<string, RebuildDecision>; disabled: boolean;
  onOverride: (key: string, value: RebuildDecision | '') => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [limit, setLimit] = useState(30);
  // Unmount the controls on the same click that closes the list. Waiting for
  // the native toggle event can leave a hidden picker next in the Tab order.
  return (
    <details open={expanded}>
      <summary tabIndex={0} aria-label={`查看路径（${REBUILD_STATUS_LABELS[group.status]}，共 ${group.entries.length} 项）`}
        onClick={event => {
          event.preventDefault();
          setExpanded(open => !open);
        }}>
        查看路径（共 {group.entries.length} 项）
      </summary>
      {expanded && (
        <ul className="mcb-rebuild-paths">
          {group.entries.slice(0, limit).map(entry => {
            const key = entry.decisionKey ?? entry.relPath;
            const path = (entry.private ? '私密目录 / ' : '') + (entry.relPath || '目标根目录');
            const choice = overrides.get(key);
            const linked = entry.copyWith !== undefined && copied.has(entry.copyWith);
            return (
              <li key={key}>
                <span>{path}</span>
                {linked ? <p className="mcb-field-hint">随主文件另存副本：{entry.copyWith}</p> : group.choices.length > 0 ? <AdaptivePicker variant="dual-line" sheetTitle="单项处理方式"
                  ariaLabel={`${path} 处理方式：${decisionLabel(choice, '使用本组选择')}`}
                  disabled={disabled} value={choice ?? ''}
                  options={[{ value: '' as const, label: '使用本组选择' }, ...group.choices.map(value => ({ value, label: REBUILD_DECISION_LABELS[value] }))]}
                  onChange={value => onOverride(key, value)} /> : null}
                {entry.reason ? <p className="mcb-field-hint">{entry.reason}</p> : null}
              </li>
            );
          })}
        </ul>
      )}
      {expanded && limit < group.entries.length ? (
        <button type="button" className="hg-btn hg-btn-sm" onClick={() => setLimit(n => n + 30)}>继续查看</button>
      ) : null}
    </details>
  );
}

const unknownOutcome = '尚未收到明确结果，请等待读取服务端状态。不要重复发起操作。';

export function RebuildModal({ draft, privateDir, accountLabel, onClose, onCompleted }: Props) {
  const [snapshot, setSnapshot] = useState<RebuildSnapshot | null>(null);
  const [selections, setSelections] = useState<Record<string, RebuildDecision | ''>>({});
  const [overrides, setOverrides] = useState<Map<string, RebuildDecision>>(() => new Map());
  const [confirmed, setConfirmed] = useState(false);
  const [issueLimit, setIssueLimit] = useState(30);
  const [busy, setBusy] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [cancelRequested, setCancelRequested] = useState(false);
  const [error, setError] = useState('');
  const completedId = useRef('');
  const requestRef = useRef<AbortController | null>(null);
  const pending = useRef(false);
  const actionHadFocus = useRef(false);
  const resultBox = useRef<HTMLDivElement>(null);
  const errorBox = useRef<HTMLDivElement>(null);

  const phase = snapshot?.state;
  const previewId = snapshot?.previewId;
  const groups = useMemo(() => groupRebuildEntries(snapshot?.entries ?? []), [snapshot?.entries]);
  const copied = useMemo(() => copiedPrimaries(groups, selections, overrides), [groups, selections, overrides]);
  const decisions = useMemo(() => buildRebuildDecisions(snapshot, selections, overrides), [snapshot, selections, overrides]);

  useLayoutEffect(() => {
    if (!busy && actionHadFocus.current && (phase || error)) {
      actionHadFocus.current = false;
      focusIfLost(errorBox.current ?? resultBox.current);
    }
  }, [busy, phase, error]);

  useEffect(() => () => requestRef.current?.abort(), []);
  useEffect(() => {
    if (!previewId || busy || (!rebuildIsActive(phase) && !uncertain)) return;
    const ctrl = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      try {
        const next = await mcbGet<RebuildSnapshot>(`tasks/rebuild/status?previewId=${encodeURIComponent(previewId)}`, ctrl.signal);
        if (ctrl.signal.aborted || next.previewId !== previewId) return;
        setSnapshot(next);
        setUncertain(false);
        setError(next.error ?? '');
        if (!rebuildIsActive(next.state)) return;
      } catch (e) {
        if (ctrl.signal.aborted) return;
        if (e instanceof MiCloudApiError && (e.code === 'REBUILD_PREVIEW_EXPIRED' || e.status === 404)) {
          setSnapshot({ previewId, state: 'expired' });
          setUncertain(false);
          setError('预览已失效，请重新扫描并确认。');
          return;
        }
        setError('暂时无法获取扫描或执行状态，将继续查询。');
      }
      if (!ctrl.signal.aborted) timer = setTimeout(() => void poll(), 1000);
    };
    timer = setTimeout(() => void poll(), 500);
    return () => {
      ctrl.abort();
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [previewId, busy, phase, uncertain]);

  useEffect(() => {
    if (snapshot?.state === 'completed' && snapshot.taskId && completedId.current !== snapshot.previewId) {
      completedId.current = snapshot.previewId;
      onCompleted(snapshot.retainedCount);
    }
  }, [snapshot, onCompleted]);

  const tooLarge = '单项选择超过 64 KiB。请用批量选择覆盖多数文件，减少单项例外后再确认；本次操作未执行。';
  const post = async (action: 'preview' | 'confirm' | 'cancel', trigger: HTMLButtonElement) => {
    if (pending.current || (action !== 'preview' && !previewId)) return;
    if (action === 'confirm' && (!decisions || !confirmed || phase !== 'ready' || uncertain)) return;
    actionHadFocus.current = trigger.matches(':focus');
    const body = action === 'preview' ? { task: draft } : action === 'confirm' ? { previewId, ...decisions } : { previewId };
    if (action === 'confirm' && !rebuildConfirmFits(body)) {
      setError(tooLarge);
      setConfirmed(false);
      return;
    }
    pending.current = true;
    setBusy(true);
    setError('');
    if (action === 'preview') {
      setSnapshot(null);
      setSelections({});
      setOverrides(new Map());
      setConfirmed(false);
      setCancelRequested(false);
      setIssueLimit(30);
    }
    const ctrl = new AbortController();
    requestRef.current = ctrl;
    try {
      const next = await mcbPost<RebuildSnapshot>(`tasks/rebuild/${action}`, body, ctrl.signal);
      if (ctrl.signal.aborted) return;
      setSnapshot(next);
      setUncertain(false);
      setError(next.error ?? '');
      if (action === 'confirm') setConfirmed(false);
      if (action === 'cancel') setCancelRequested(rebuildIsActive(next.state));
    } catch (e) {
      if (ctrl.signal.aborted) return;
      if (e instanceof MiCloudApiError && ['REBUILD_PREVIEW_EXPIRED', 'REBUILD_CHANGED'].includes(e.code ?? '')) {
        setSnapshot(previewId ? { previewId, state: 'expired' } : null);
        setSelections({});
        setConfirmed(false);
        setUncertain(false);
        setError('目录、云端内容或任务归属已变化，请重新扫描并确认。');
      } else if (action === 'confirm' && e instanceof MiCloudApiError &&
                 (e.status === 413 || e.code === 'REBUILD_INVALID_DECISIONS' || e.code === 'REBUILD_BUSY')) {
        setError(e.status === 413 ? tooLarge : e.message);
        setConfirmed(false);
        setUncertain(false);
      } else if (previewId && action !== 'preview') {
        setUncertain(true);
        setConfirmed(false);
        setError(e instanceof MiCloudApiError && e.status > 0 ? e.message : unknownOutcome);
      } else {
        setError(e instanceof Error ? e.message : '无法开始扫描，请检查后重试。');
      }
    } finally {
      pending.current = false;
      requestRef.current = null;
      if (!ctrl.signal.aborted) setBusy(false);
    }
  };

  const active = rebuildIsActive(phase);
  const cancellable = rebuildMayCancel(phase);
  const canClose = !busy && !active && phase !== 'ready' && !uncertain;
  const canLeaveUnconfirmed = !busy && (active || uncertain) && Boolean(error);
  const canScan = !busy && (!phase || phase === 'expired' || phase === 'cancelled' || (phase === 'failed' && snapshot?.errorCode !== 'REBUILD_CONFIG_ROLLBACK_FAILED'));
  const progress = snapshot?.progress;
  const knownTotal = Number.isFinite(progress?.total) && (progress?.total ?? 0) > 0 && Number.isFinite(progress?.scanned);

  return (
    <HyperGlassModal
      isOpen nested size="wide" modalId="mcb-rebuild-modal"
      title="原位重建备份任务" subtitle="先核对现有文件，再决定如何处理差异"
      triggerElementId="mcb-task-rebuild-btn" closeDisabled={!canClose} onClose={onClose}
      dialogTestId="mcb-rebuild-dialog"
      footer={({ onRequestClose }) => (
        <div className="mcb-modal-footer-actions">
          {canClose ? <button type="button" className="hg-btn" onClick={onRequestClose}>返回配置</button> : null}
          {canLeaveUnconfirmed ? <button type="button" className="hg-btn" onClick={onClose}>离开预览（不等于取消）</button> : null}
          {cancellable ? <button type="button" className="hg-btn" disabled={busy || cancelRequested} onClick={event => void post('cancel', event.currentTarget)} data-testid="mcb-rebuild-cancel">{cancelRequested ? '已请求取消，等待结束…' : '取消重建'}</button> : null}
          {canScan || (!phase && busy) ? (
            <button type="button" className="hg-btn hg-btn-primary" disabled={busy} onClick={event => void post('preview', event.currentTarget)} data-testid="mcb-rebuild-scan">
              {busy ? '正在发起…' : phase ? '重新扫描' : '开始完整扫描'}
            </button>
          ) : null}
          {phase === 'ready' ? (
            <button type="button" className="hg-btn hg-btn-primary" disabled={busy || uncertain || !decisions || !confirmed}
              onClick={event => void post('confirm', event.currentTarget)} data-testid="mcb-rebuild-confirm">确认并执行</button>
          ) : null}
        </div>
      )}
    >
      <div className="mcb-form-stack">
        <div className="hg-modal-info-box">
          <p>所属账号：{accountLabel}</p>
          <p className="mcb-rebuild-paths">目标目录：{String(draft.targetDir ?? '')}</p>
          {privateDir ? <p className="mcb-rebuild-paths">私密目录：{privateDir}</p> : null}
          <p>扫描会对照所选的云端内容，核对目录、文件摘要和可用的旧备份记录。仅凭同名或相同大小不会跳过下载。仅本地存在的文件不会被删除。</p>
          {!phase ? <p>扫描不会改写目标目录，也不会创建新任务。</p> : null}
        </div>
        {error ? <div ref={errorBox} tabIndex={-1} className="hg-modal-danger-box" role="alert">{error}
          {canLeaveUnconfirmed ? <p>离开界面不代表执行已停止。若已提交操作，请返回任务列表核对结果，不要重复提交。</p> : null}
        </div> : null}
        {phase && phase !== 'completed' ? (
          <div ref={resultBox} tabIndex={-1} role="status"
            className={active || phase === 'ready' ? 'hg-modal-info-box' : 'hg-modal-warn-box'}>
            {active ? <>
              <strong>{phase === 'scanning' ? '正在完整扫描本地和云端…' : '正在执行已确认的重建…'}</strong>
              <p>{knownTotal ? `已处理 ${progress?.scanned} / ${progress?.total} 项` : '尚未取得可计算的总量，请耐心等待。'}</p>
              {knownTotal ? <ProgressBar ariaLabel="原位重建进度" spec={{ kind: 'task', percent: Math.max(0, Math.min(100, (progress?.scanned ?? 0) / (progress?.total ?? 1) * 100)), phase: 'running' }} /> : (
                <div className="hg-op-indeterminate-track" role="progressbar" aria-label="原位重建进行中"><div className="hg-op-indeterminate-bar" /></div>
              )}
              {phase === 'applying' ? <p>取消或失败可能保留已安全落盘的文件，重新执行前需要再次扫描，不能假定任务已创建。</p> : null}
            </> : phase === 'ready' ? <>
              <strong>{snapshot?.complete === true ? '本次目录扫描已完成' : '扫描不完整，禁止提交'}</strong>
              <p>{snapshot?.evidenceStatus === 'same_task_archive' ? '存在服务端认定的可信旧记录；仍逐项校验磁盘摘要。' : '只有本次实际核验成功的文件才能复用；没有依据的文件不会标记为已备份。'}</p>
              <p>仅本地存在的文件不会被自动删除。没有相符摘要或文件目录冲突时，可能需要手动整理后重新扫描。</p>
            </> : (
              phase === 'cancelled' ? '本次操作已取消。已完成的本地写入可能保留，请重新扫描。'
              : phase === 'expired' ? '预览已失效，必须重新扫描和确认。'
                : snapshot?.errorCode === 'REBUILD_CONFIG_ROLLBACK_FAILED' ? '请先核对任务配置，不要重新扫描。' : '未能完成重建，请检查提示后重新扫描。'
            )}
          </div>
        ) : null}
        {phase === 'completed' && !snapshot?.taskId ? (
          <div ref={errorBox} tabIndex={-1} className="hg-modal-danger-box" role="alert">服务端未返回已创建任务的标识，不能认定重建成功，请返回任务列表核对。</div>
        ) : null}
        {phase === 'ready' ? (
          <>
            {(snapshot?.issues?.length ?? 0) > 0 ? (
              <div className="hg-modal-danger-box" role="alert">
                扫描存在 {snapshot?.issues?.length} 项问题，不能执行。请处理后取消本预览并重新扫描。
                <ul className="mcb-rebuild-paths">{snapshot?.issues?.slice(0, issueLimit).map((issue,i) =>
                  <li key={i}>{issue.private ? '私密目录 / ' : ''}{issue.relPath || '目标根目录'}：{issue.reason}</li>)}</ul>
                {issueLimit < (snapshot?.issues?.length ?? 0) ? <button type="button" className="hg-btn hg-btn-sm"
                  onClick={() => setIssueLimit(n => n + 30)}>继续查看问题</button> : null}
              </div>
            ) : null}
            {groups.map(group => (
              <section key={group.id} className="hg-modal-info-box">
                <strong>{REBUILD_STATUS_LABELS[group.status]}（{group.entries.length} 项）</strong>
                {isRebuildConflict(group.status) ? (
                  group.choices.length > 0 ? <AdaptivePicker sheetTitle="批量处理方式" variant="dual-line"
                    ariaLabel={`${REBUILD_STATUS_LABELS[group.status]}处理方式：${decisionLabel(selections[group.id], '请选择处理方式')}`}
                    testId={`mcb-rebuild-choice-${group.status}`}
                    options={[{ value: '' as const, label: '请选择处理方式' }, ...group.choices.map(value => ({ value, label: REBUILD_DECISION_LABELS[value] }))]}
                    value={selections[group.id] ?? ''}
                    disabled={busy || uncertain}
                    onChange={choice => { setSelections(prev => ({...prev,[group.id]:choice})); setConfirmed(false); }}
                  /> : <p className="mcb-field-error">无可安全执行的处理方式；请手动处理后再扫描。</p>
                ) : <p>{group.status === 'identical' ? '不重新下载。' : group.status === 'local_only' ? '保留现有文件。' : '执行时下载缺少的云端文件。'}</p>}
                {isRebuildConflict(group.status) && !group.choices.includes('keep_both') && group.entries.some(e => e.copyWith !== undefined && copied.has(e.copyWith)) ?
                  <p className="mcb-field-error">附属文件无法随主文件另存副本，请更改主文件的处理方式。</p> : null}
                <GroupPaths group={group} copied={copied} overrides={overrides} disabled={busy || uncertain} onOverride={(key, value) => {
                  setOverrides(prev => { const next = new Map(prev); if (value) next.set(key, value); else next.delete(key); return next; });
                  setConfirmed(false);
                }} />
              </section>
            ))}
            <div className="hg-modal-warn-box">
              <p>保留云端会先保护旧文件，再采用云端版本；保留本地不等于已验证云端内容；保留两者将另存云端副本。预览到执行之间的变化会触发重新确认。</p>
              <HyperGlassCheckbox checked={confirmed} disabled={busy || uncertain || !decisions}
                onChange={setConfirmed} label="我已核对账号、目录与批量处理方式，确认执行重建并按原配置创建任务"
                testId="mcb-rebuild-explicit-confirm" />
            </div>
          </>
        ) : null}
      </div>
    </HyperGlassModal>
  );
}
