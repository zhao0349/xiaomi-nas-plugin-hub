import { useCallback, useEffect, useRef, useState } from 'react';
import { HyperGlassModal } from '../../../../frontend/src/components/HyperGlassModal';
import { useNotificationCenter } from '../../../../frontend/src/components/NotificationCenterProvider';
import { workbenchApiGet, workbenchApiPost, type WorkbenchRuntimeContext } from '../../../../frontend/src/lib/workbenchClient';

interface CleanupJob {
  id: string; status: 'running' | 'completed' | 'failed'; scanned: number; removed: number; error?: string;
}
interface CleanupNotice { id: string; removed: number; runs: number }
type Result = { job: CleanupJob | null; notice: CleanupNotice | null };
const base = '/api/recordings/missing-cleanup/';

export function useMissingCleanup(ctx: WorkbenchRuntimeContext | null) {
  const { refresh: refreshNotifications, summary: notifSummary, toast } = useNotificationCenter();
  const notifActiveCountRef = useRef<number>(notifSummary.activeCount);
  notifActiveCountRef.current = notifSummary.activeCount;
  const followUpRefreshTimerRef = useRef<number | null>(null);
  const [job, setJob] = useState<CleanupJob | null>(null);
  const [notice, setNotice] = useState<CleanupNotice | null>(null);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const version = useRef(0);
  const prevJobStatusRef = useRef<{ id: string; status: CleanupJob['status'] } | null>(null);
  const prevErrorRef = useRef('');
  const refresh = useCallback(async () => {
    if (pending.current) return;
    const request = ++version.current;
    if (!ctx) return;
    try {
      const r = await workbenchApiGet<Result>(ctx, base + 'status');
      if (request !== version.current) return;
      if (!r.ok || !r.data) throw new Error(r.error || '无法读取失效记录清理状态');
      setJob(r.data.job); setNotice(r.data.notice); setReady(true); setError('');
      if (r.data.job?.status === 'running' && notifActiveCountRef.current === 0) {
        void refreshNotifications();
      }
    } catch (e) {
      if (request === version.current) { setReady(false); setError(e instanceof Error ? e.message : '读取清理状态失败'); }
    }
  }, [ctx, refreshNotifications]);
  useEffect(() => () => {
    version.current++;
    if (followUpRefreshTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(followUpRefreshTimerRef.current);
      followUpRefreshTimerRef.current = null;
    }
  }, [refresh]);

  async function change(action: 'start' | 'dismiss', jobId?: string) {
    if (pending.current || !ready || (action === 'start' && job?.status === 'running') || !ctx) return false;
    const request = ++version.current;
    pending.current = true; setBusy(true); setError('');
    try {
      const body = action === 'start' ? { confirmed: true } : { jobId };
      const r = await workbenchApiPost<Result>(ctx, base + action, body);
      if (!r.ok || !r.data) throw new Error(r.error || '失效记录清理请求失败');
      const next = r.data;
      if (request !== version.current) return false;
      setJob(next.job); setNotice(next.notice);
      if (action === 'start') {
        void refreshNotifications();
        if (typeof window !== 'undefined') {
          if (followUpRefreshTimerRef.current !== null) {
            window.clearTimeout(followUpRefreshTimerRef.current);
          }
          followUpRefreshTimerRef.current = window.setTimeout(() => {
            followUpRefreshTimerRef.current = null;
            void refreshNotifications();
          }, 300);
        }
        if (next.job?.status === 'completed') {
          toast(`已清除 ${next.job.removed} 条失效录像记录`);
        } else if (next.job?.status === 'failed') {
          toast(`失效录像记录清理失败：${next.job.error || '请重新检查录像库。'}`);
        } else if (!next.job && next.notice) {
          toast(`已清除 ${next.notice.removed} 条失效录像记录`);
        } else {
          toast('开始清理失效录像记录');
        }
      }
      return true;
    } catch (e) {
      if (request === version.current) setError(e instanceof Error ? e.message : '失效记录清理请求失败');
      return false;
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  useEffect(() => {
    if (error && error !== prevErrorRef.current) {
      toast(error);
    }
    prevErrorRef.current = error;
  }, [error, toast]);

  useEffect(() => {
    const prevJob = prevJobStatusRef.current;
    if (job) {
      if (prevJob && prevJob.id === job.id && prevJob.status === 'running') {
        if (job.status === 'failed') {
          void refreshNotifications();
          toast(`失效录像记录清理失败：${job.error || '请重新检查录像库。'}`);
        } else if (job.status === 'completed') {
          void refreshNotifications();
          toast(`已清除 ${job.removed} 条失效录像记录`);
        }
      }
      prevJobStatusRef.current = { id: job.id, status: job.status };
    } else {
      prevJobStatusRef.current = null;
    }
  }, [job, refreshNotifications, toast]);

  return { job, notice, ready, busy, error, refresh, start: () => change('start'), dismiss: (id: string) => change('dismiss', id) };
}
export type MissingCleanup = ReturnType<typeof useMissingCleanup>;

export function MissingCleanupTrigger({ cleanup, open, onOpen }: {
  cleanup: MissingCleanup; open: boolean; onOpen: () => void;
}) {
  const running = cleanup.job?.status === 'running';
  return (
    <div className="nvr-missing-action">
      <button
        type="button"
        id="nvr-missing-open"
        className="hg-btn hg-btn-sm"
        aria-expanded={open}
        disabled={!cleanup.ready || cleanup.busy || running}
        data-testid="nvr-missing-open"
        onClick={onOpen}
      >
        {running ? '正在清理失效记录…' : '删除失效记录'}
      </button>
    </div>
  );
}

export function MissingCleanupModal({ isOpen, cleanup, onClose, onStarted }: {
  isOpen: boolean; cleanup: MissingCleanup; onClose: () => void; onStarted: () => void;
}) {
  const running = cleanup.job?.status === 'running';
  return (
    <HyperGlassModal
      isOpen={isOpen}
      nested
      modalId="nvr-missing-warning"
      dialogTestId="nvr-missing-warning"
      title="清理整个录像库的失效记录？"
      triggerElementId="nvr-missing-open"
      closeDisabled={cleanup.busy}
      onClose={onClose}
      footer={({ onRequestClose }) => (
        <>
          <button type="button" className="hg-btn" disabled={cleanup.busy} onClick={onRequestClose}>
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-danger"
            disabled={cleanup.busy || running}
            data-testid="nvr-missing-confirm"
            onClick={async () => {
              if (await cleanup.start()) {
                onStarted();
              }
            }}
          >
            {cleanup.busy ? '清理中…' : '确认清理'}
          </button>
        </>
      )}
    >
      <div className="hg-workbench-stack" style={{ gap: 12 }}>
        <p style={{ margin: 0 }}>
          将跨全部摄像机和日期，只核对记录所在目录中是否有对应文件名。清除后，即使把同名原片放回原处，这条记录也不会恢复。
        </p>
        {cleanup.error ? (
          <div role="alert" className="hg-modal-danger-box">
            {cleanup.error}
          </div>
        ) : null}
      </div>
    </HyperGlassModal>
  );
}
