import { useCallback, useEffect, useRef, useState } from 'react';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { useNotificationCenter } from '../../components/NotificationCenterProvider';
import type { NotificationPublishInput } from '../../lib/notificationCenter';
import { workbenchApiGet, workbenchApiPost, type WorkbenchRuntimeContext } from '../../lib/workbenchClient';

interface CleanupJob {
  id: string; status: 'running' | 'completed' | 'failed'; scanned: number; removed: number; error?: string;
}
interface CleanupNotice { id: string; removed: number; runs: number }
type Result = { job: CleanupJob | null; notice: CleanupNotice | null };
const base = '/api/recordings/missing-cleanup/';
const MISSING_CLEANUP_NOTIF_PREFIX = 'nvr:missing-cleanup:';

function toCleanupNotifId(rawId: string): string {
  return `${MISSING_CLEANUP_NOTIF_PREFIX}${rawId.replace(/[^A-Za-z0-9:._-]/g, '_')}`.slice(0, 96);
}

export function useMissingCleanup(ctx: WorkbenchRuntimeContext | null) {
  const { publish, remove, toast, registerDismissListener } = useNotificationCenter();
  const [job, setJob] = useState<CleanupJob | null>(null);
  const [notice, setNotice] = useState<CleanupNotice | null>(null);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const version = useRef(0);
  const prevJobStatusRef = useRef<{ id: string; status: CleanupJob['status'] } | null>(null);
  const prevNoticeIdRef = useRef<string | null>(null);
  const prevErrorRef = useRef('');
  const dismissedIdsRef = useRef<Set<string>>(new Set());
  const publishedSigRef = useRef<Map<string, string>>(new Map());
  const notifIdToRawIdRef = useRef<Map<string, string>>(new Map());
  const readyRef = useRef(ready);
  readyRef.current = ready;
  const dismissQueueRef = useRef<string[]>([]);
  const drainingDismissRef = useRef(false);
  const refresh = useCallback(async () => {
    if (pending.current) return;
    const request = ++version.current;
    if (!ctx) return;
    try {
      const r = await workbenchApiGet<Result>(ctx, base + 'status');
      if (request !== version.current) return;
      if (!r.ok || !r.data) throw new Error(r.error || '无法读取失效记录清理状态');
      setJob(r.data.job); setNotice(r.data.notice); setReady(true); setError('');
    } catch (e) {
      if (request === version.current) { setReady(false); setError(e instanceof Error ? e.message : '读取清理状态失败'); }
    }
  }, [ctx]);
  useEffect(() => () => { version.current++; }, [refresh]);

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
        if (next.job?.status === 'completed') {
          const runs = next.notice?.id === next.job.id ? next.notice.runs : 1;
          const removed = next.notice?.id === next.job.id ? next.notice.removed : next.job.removed;
          toast(`${runs > 1 ? '累计' : ''}已清除 ${removed} 条失效录像记录`);
        } else if (next.job?.status === 'failed') {
          toast(`失效录像记录清理失败：${next.job.error || '请重新检查录像库。'}`);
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
      if (dismissQueueRef.current.length > 0 && readyRef.current) {
        void drainDismissQueue();
      }
    }
  }
  const changeRef = useRef(change);
  changeRef.current = change;

  const drainDismissQueue = useCallback(async () => {
    if (drainingDismissRef.current) return;
    drainingDismissRef.current = true;
    try {
      while (dismissQueueRef.current.length > 0) {
        if (!readyRef.current || pending.current) {
          break;
        }
        const nextId = dismissQueueRef.current[0];
        const ok = await changeRef.current('dismiss', nextId);
        if (dismissQueueRef.current[0] === nextId) {
          dismissQueueRef.current.shift();
        }
        if (!ok) {
          break;
        }
      }
    } finally {
      drainingDismissRef.current = false;
      if (dismissQueueRef.current.length > 0 && readyRef.current && !pending.current) {
        void drainDismissQueue();
      }
    }
  }, []);

  const enqueueBackendDismiss = useCallback(
    (targetId: string) => {
      if (!targetId) return;
      dismissedIdsRef.current.add(targetId);
      const nid = toCleanupNotifId(targetId);
      publishedSigRef.current.delete(nid);
      if (!dismissQueueRef.current.includes(targetId)) {
        dismissQueueRef.current.push(targetId);
      }
      void drainDismissQueue();
    },
    [drainDismissQueue],
  );

  useEffect(() => {
    if (ready && dismissQueueRef.current.length > 0 && !pending.current) {
      void drainDismissQueue();
    }
  }, [ready, drainDismissQueue]);

  useEffect(() => {
    return registerDismissListener((dismissedIds) => {
      for (const nid of dismissedIds) {
        if (!nid.startsWith(MISSING_CLEANUP_NOTIF_PREFIX)) continue;
        const targetId =
          notifIdToRawIdRef.current.get(nid) ?? nid.slice(MISSING_CLEANUP_NOTIF_PREFIX.length);
        if (!targetId) continue;
        enqueueBackendDismiss(targetId);
      }
    });
  }, [enqueueBackendDismiss, registerDismissListener]);

  useEffect(() => {
    if (error && error !== prevErrorRef.current) {
      toast(error);
    }
    prevErrorRef.current = error;
  }, [error, toast]);

  useEffect(() => {
    if (!ctx) return;
    const publishIfChanged = (rawId: string, payload: NotificationPublishInput) => {
      notifIdToRawIdRef.current.set(payload.id, rawId);
      const sig = JSON.stringify(payload);
      if (publishedSigRef.current.get(payload.id) === sig) {
        return;
      }
      publishedSigRef.current.set(payload.id, sig);
      void publish(payload).then((result) => {
        if (result === 'dismissed' && payload.status !== 'running' && payload.status !== 'queued') {
          enqueueBackendDismiss(rawId);
        } else if (result === 'failed' && publishedSigRef.current.get(payload.id) === sig) {
          publishedSigRef.current.delete(payload.id);
        }
      });
    };

    const prevJob = prevJobStatusRef.current;
    if (job) {
      const jobNotifId = toCleanupNotifId(job.id);
      if (job.status === 'running') {
        publishIfChanged(job.id, {
          id: jobNotifId,
          ownerPluginId: 'nvr',
          ownerLabel: '摄像头录像',
          title: '清理失效录像记录',
          status: 'running',
          stage: 'scanning',
          progressMode: 'indeterminate',
          detail: `正在清理失效录像记录，已检查 ${job.scanned} 条。`,
          leaseMs: 180_000,
          testId: 'nvr-missing-job',
        });
      } else if (job.status === 'failed') {
        if (dismissedIdsRef.current.has(job.id)) {
          enqueueBackendDismiss(job.id);
        } else {
          publishIfChanged(job.id, {
            id: jobNotifId,
            ownerPluginId: 'nvr',
            ownerLabel: '摄像头录像',
            title: '清理失效录像记录',
            status: 'failed',
            stage: 'failed',
            progressMode: 'indeterminate',
            detail: '失效录像记录清理失败，请重新检查录像库。',
            error: job.error || '请重新检查录像库。',
            testId: 'nvr-missing-job',
          });
        }
        if (prevJob && prevJob.id === job.id && prevJob.status === 'running') {
          toast(`失效录像记录清理失败：${job.error || '请重新检查录像库。'}`);
        }
      } else if (job.status === 'completed' && prevJob && prevJob.id === job.id && prevJob.status === 'running') {
        const runs = notice?.id === job.id ? notice.runs : 1;
        const removed = notice?.id === job.id ? notice.removed : job.removed;
        toast(`${runs > 1 ? '累计' : ''}已清除 ${removed} 条失效录像记录`);
      }
      prevJobStatusRef.current = { id: job.id, status: job.status };
    } else {
      prevJobStatusRef.current = null;
    }

    if (notice) {
      const noticeNotifId = toCleanupNotifId(notice.id);
      if (prevNoticeIdRef.current && prevNoticeIdRef.current !== notice.id) {
        const prevNotifId = toCleanupNotifId(prevNoticeIdRef.current);
        publishedSigRef.current.delete(prevNotifId);
        notifIdToRawIdRef.current.delete(prevNotifId);
        void remove(prevNotifId);
      }
      prevNoticeIdRef.current = notice.id;
      if (dismissedIdsRef.current.has(notice.id)) {
        enqueueBackendDismiss(notice.id);
      } else {
        publishIfChanged(notice.id, {
          id: noticeNotifId,
          ownerPluginId: 'nvr',
          ownerLabel: '摄像头录像',
          title: '清理失效录像记录',
          status: 'succeeded',
          stage: 'completed',
          progressMode: 'determinate',
          percent: 100,
          detail: `${notice.runs > 1 ? '累计' : ''}已清除 ${notice.removed} 条失效录像记录`,
          testId: 'nvr-missing-notice',
        });
      }
    } else {
      prevNoticeIdRef.current = null;
    }
  }, [ctx, enqueueBackendDismiss, job, notice, publish, remove, toast]);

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
