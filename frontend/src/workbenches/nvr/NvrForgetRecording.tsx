import { useEffect, useRef, useState } from 'react';
import { workbenchApiPost, type WorkbenchRuntimeContext } from '../../lib/workbenchClient';
import type { NvrTimelineSegment } from '../../lib/nvrState';

export function ForgetRecording({ segment, ctx, demo, onDeleted }: {
  segment: NvrTimelineSegment; ctx: WorkbenchRuntimeContext | null; demo: boolean; onDeleted: () => void;
}) {
  const host = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [confirmationId, setConfirmationId] = useState('');
  const [sending, setSending] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    if (!open) return;
    const abort = new AbortController();
    const request = async () => {
      try {
        if (!ctx) throw new Error('录像服务不可用');
        const r = await workbenchApiPost<{ confirmationId: string }>(ctx, '/api/recordings/delete-request',
          { cameraId: segment.cameraId, recordingId: segment.id }, { signal: abort.signal });
        if (!r.ok || !r.data?.confirmationId) throw new Error(r.error || '获取删除确认失败');
        if (!abort.signal.aborted) setConfirmationId(r.data.confirmationId);
      } catch (e) { if (!abort.signal.aborted) setError(e instanceof Error ? e.message : '获取删除确认失败'); }
    };
    if (demo) setConfirmationId('demo'); else void request();
    return () => abort.abort();
  }, [ctx, demo, open, segment.cameraId, segment.id]);
  useEffect(() => {
    const container = host.current;
    if (!open || sending || !container) return;
    const outside = (e: PointerEvent) => { if (!e.composedPath().includes(container)) setOpen(false); };
    const escape = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('pointerdown', outside); document.addEventListener('keydown', escape);
    return () => { document.removeEventListener('pointerdown', outside); document.removeEventListener('keydown', escape); };
  }, [open, sending]);
  const confirm = async () => {
    if (!confirmationId || sending) return;
    setSending(true);
    try {
      if (!demo) {
        if (!ctx) throw new Error('录像服务不可用');
        const r = await workbenchApiPost<{ deleted: boolean }>(ctx, '/api/recordings/delete-confirm', { confirmationId });
        if (!r.ok || !r.data?.deleted) throw new Error(r.error || '删除记录失败');
      }
      onDeleted();
    } catch (e) {
      setConfirmationId(''); setError(e instanceof Error ? e.message : '删除记录失败');
    } finally { setSending(false); }
  };
  return <div ref={host} className="nvr-forget">
    <button className="hg-btn hg-btn-sm" aria-expanded={open} disabled={sending} onClick={() => {
      setError(''); setConfirmationId(''); setOpen(!open);
    }}>删除</button>
    {open && <div className="hg-dm-panel nvr-forget-card" role="dialog" aria-label="确认删除录像记录">
      <strong>删除这条录像记录？</strong><p>插件将停止追踪这份录像，NAS 上的原文件会保留。</p>
      {error && <p role="alert">{error}</p>}
      <div className="hg-nvr-controls-group"><button className="hg-btn hg-btn-sm" disabled={sending} onClick={() => setOpen(false)}>取消</button>
        <button className="hg-btn hg-btn-danger hg-btn-sm" disabled={!confirmationId || sending} onClick={() => void confirm()}>
          {sending ? '删除中…' : '确认删除'}</button></div>
    </div>}
  </div>;
}
