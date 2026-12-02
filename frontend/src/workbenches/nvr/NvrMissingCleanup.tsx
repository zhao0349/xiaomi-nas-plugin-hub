import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useModalKeyboardFocus } from '../../components/useModalKeyboardFocus';
import { workbenchApiGet, workbenchApiPost, type WorkbenchRuntimeContext } from '../../lib/workbenchClient';

interface CleanupJob {
  id: string; status: 'running' | 'completed' | 'failed'; scanned: number; removed: number; error?: string;
}
interface CleanupNotice { id: string; removed: number; runs: number }
type Result = { job: CleanupJob | null; notice: CleanupNotice | null };
const base = '/api/recordings/missing-cleanup/';
const demoKey = 'nvr.demo.missing-cleanup';

function readDemo(): Result {
  const saved = localStorage.getItem(demoKey);
  const result: Result = saved ? JSON.parse(saved) : { job: null, notice: null };
  const job = result.job;
  if (job?.status === 'running' && Date.now() >= Number(job.id) + 2000) {
    job.status = 'completed';
    result.notice = { id: job.id, removed: (result.notice?.removed ?? 0) + job.removed, runs: (result.notice?.runs ?? 0) + 1 };
    localStorage.setItem(demoKey, JSON.stringify(result));
  }
  return result;
}

export function useMissingCleanup(ctx: WorkbenchRuntimeContext | null, demo: boolean) {
  const [job, setJob] = useState<CleanupJob | null>(null);
  const [notice, setNotice] = useState<CleanupNotice | null>(null);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const version = useRef(0);
  const refresh = useCallback(async () => {
    if (pending.current) return;
    const request = ++version.current;
    if (!demo && !ctx) return;
    try {
      const r = demo ? { ok: true, data: readDemo(), error: '' } :
        await workbenchApiGet<Result>(ctx!, base + 'status');
      if (request !== version.current) return;
      if (!r.ok || !r.data) throw new Error(r.error || '无法读取失效记录清理状态');
      setJob(r.data.job); setNotice(r.data.notice); setReady(true); setError('');
    } catch (e) {
      if (request === version.current) { setReady(false); setError(e instanceof Error ? e.message : '读取清理状态失败'); }
    }
  }, [ctx, demo]);
  useEffect(() => () => { version.current++; }, [refresh]);

  async function change(action: 'start' | 'dismiss', jobId?: string) {
    if (pending.current || !ready || (action === 'start' && job?.status === 'running') || (!demo && !ctx)) return false;
    const request = ++version.current;
    pending.current = true; setBusy(true); setError('');
    try {
      let next: Result;
      if (demo) {
        next = readDemo();
        if (action === 'start') next.job = { id: String(Date.now()), status: 'running', scanned: 0, removed: 0 };
        else if (next.notice?.id === jobId) next.notice = null;
        else if (next.job?.status === 'failed' && next.job.id === jobId) next.job = null;
        localStorage.setItem(demoKey, JSON.stringify(next));
      } else {
        const body = action === 'start' ? { confirmed: true } : { jobId };
        const r = await workbenchApiPost<Result>(ctx!, base + action, body);
        if (!r.ok || !r.data) throw new Error(r.error || '失效记录清理请求失败');
        next = r.data;
      }
      if (request !== version.current) return false;
      setJob(next.job); setNotice(next.notice);
      return true;
    } catch (e) {
      if (request === version.current) setError(e instanceof Error ? e.message : '失效记录清理请求失败');
      return false;
    } finally { pending.current = false; setBusy(false); }
  }
  return { job, notice, ready, busy, error, refresh, start: () => change('start'), dismiss: (id: string) => change('dismiss', id) };
}
export type MissingCleanup = ReturnType<typeof useMissingCleanup>;

export function MissingCleanupNotice({ cleanup }: { cleanup: MissingCleanup }) {
  const { job, notice, error } = cleanup;
  return <>
    {notice && <div className="hg-nvr-banner is-warn" role="status" data-testid="nvr-missing-notice">
      <span>{notice.runs > 1 ? '累计' : ''}已清除 {notice.removed} 条失效录像记录</span>
      <button type="button" className="hg-btn hg-btn-sm" disabled={cleanup.busy || !cleanup.ready}
        data-testid="nvr-missing-dismiss" onClick={() => void cleanup.dismiss(notice.id)}>清除提示</button>
    </div>}
    {job && job.status !== 'completed' && <div className={'hg-nvr-banner ' + (job.status === 'failed' ? 'is-error' : 'is-info')}
      role={job.status === 'failed' ? 'alert' : 'status'} data-testid="nvr-missing-job">
      <span>{job.status === 'running' ? `正在清理失效录像记录，已检查 ${job.scanned} 条。` :
        `失效录像记录清理失败：${job.error || '请重新检查录像库。'}`}</span>
      {job.status === 'failed' && <button type="button" className="hg-btn hg-btn-sm" disabled={cleanup.busy || !cleanup.ready}
        onClick={() => void cleanup.dismiss(job.id)}>关闭错误提示</button>}
    </div>}
    {error && <div className="hg-nvr-banner is-error" role="alert">{error}</div>}
  </>;
}

export function MissingCleanupAction({ cleanup, onStarted }: { cleanup: MissingCleanup; onStarted: () => void }) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const card = useRef<HTMLDivElement>(null);
  const holder = useRef<HTMLDivElement>(null);
  const { restoreTriggerFocus } = useModalKeyboardFocus({ layerId: 'nvr-missing-warning', isOpen: open,
    dialogRef: card, triggerRef: trigger, disabled: cleanup.busy, onCancel: () => setOpen(false) });
  useLayoutEffect(() => {
    const anchor = holder.current, panel = card.current;
    const dialog = anchor?.closest<HTMLElement>('.hg-modal-dialog');
    if (!open || !panel || !anchor || !dialog) return;
    const measure = () => {
      const bounds = dialog.getBoundingClientRect();
      const scale = bounds.height / dialog.offsetHeight || 1;
      panel.style.maxHeight = Math.max(0, (anchor.getBoundingClientRect().top - bounds.top) / scale - 12) + 'px';
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(dialog); observer.observe(anchor);
    return () => observer.disconnect();
  }, [open]);
  useEffect(() => {
    const el = holder.current;
    if (!open || !el || cleanup.busy) return;
    const outside = (e: Event) => { if (!e.composedPath().includes(el)) setOpen(false); };
    el.ownerDocument.addEventListener('pointerdown', outside, true);
    return () => el.ownerDocument.removeEventListener('pointerdown', outside, true);
  }, [open, cleanup.busy]);
  const running = cleanup.job?.status === 'running';
  return <div className="nvr-missing-action" ref={holder}>
    <button type="button" ref={trigger} className="hg-btn hg-btn-sm" aria-expanded={open}
      disabled={!cleanup.ready || cleanup.busy || running} data-testid="nvr-missing-open" onClick={() => setOpen(!open)}>
      {running ? '正在清理失效记录…' : '删除失效记录'}</button>
    {open && <div ref={card} tabIndex={-1} role="dialog" aria-label="确认清理全库失效记录"
      className="hg-dm-panel nvr-missing-warning" data-testid="nvr-missing-warning">
      <strong>清理整个录像库的失效记录？</strong>
      <p>将跨全部摄像机和日期，只核对记录所在目录中是否有对应文件名。清除后，即使把同名原片放回原处，这条记录也不会恢复。</p>
      {cleanup.error && <p role="alert">{cleanup.error}</p>}
      <div className="hg-nvr-controls-group"><button type="button" className="hg-btn hg-btn-sm" disabled={cleanup.busy}
        onClick={() => { setOpen(false); restoreTriggerFocus(); }}>取消</button>
        <button type="button" className="hg-btn hg-btn-sm hg-btn-danger" disabled={cleanup.busy || running}
          data-testid="nvr-missing-confirm" onClick={async () => { if (await cleanup.start()) onStarted(); }}>确认清理</button></div>
    </div>}
  </div>;
}
