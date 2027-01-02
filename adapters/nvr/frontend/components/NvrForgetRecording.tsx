import { useEffect, useRef, useState } from 'react';
import { HyperGlassModal } from '../../../../frontend/src/components/HyperGlassModal';
import { formatClockTime, type NvrTimelineSegment } from '../lib/nvrState';
import { workbenchApiPost, type WorkbenchRuntimeContext } from '../../../../frontend/src/lib/workbenchClient';
import { NvrDialogLayer, nvrDialogSurface, type NvrDialogSurface } from './NvrDialogLayer';

export function ForgetRecording({ segment, ctx, onDeleted }: {
  segment: NvrTimelineSegment; ctx: WorkbenchRuntimeContext | null; onDeleted: () => void;
}) {
  const triggerRef = useRef<HTMLButtonElement>(null);
  const confirmControllerRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);
  const [open, setOpen] = useState(false);
  const [surface, setSurface] = useState<NvrDialogSurface | null>(null);
  const [confirmationId, setConfirmationId] = useState('');
  const [requestNonce, setRequestNonce] = useState(0);
  const [requesting, setRequesting] = useState(false);
  const [requestError, setRequestError] = useState('');
  const [confirmError, setConfirmError] = useState('');
  const [sending, setSending] = useState(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      confirmControllerRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (!open) return;
    const abort = new AbortController();
    setRequesting(true);
    setRequestError('');
    setConfirmationId('');
    const request = async () => {
      try {
        if (!ctx) throw new Error('录像服务不可用');
        const r = await workbenchApiPost<{ confirmationId: string }>(
          ctx,
          '/api/recordings/delete-request',
          { cameraId: segment.cameraId, recordingId: segment.id },
          { signal: abort.signal },
        );
        if (abort.signal.aborted || !mountedRef.current) return;
        if (!r.ok || !r.data?.confirmationId) throw new Error(r.error || '获取删除确认失败');
        setConfirmationId(r.data.confirmationId);
      } catch (e) {
        if (!abort.signal.aborted && mountedRef.current) {
          setRequestError(e instanceof Error ? e.message : '获取删除确认失败');
        }
      } finally {
        if (!abort.signal.aborted && mountedRef.current) {
          setRequesting(false);
        }
      }
    };
    void request();
    return () => abort.abort();
  }, [ctx, open, requestNonce, segment.cameraId, segment.id]);

  const handleClose = () => {
    if (sending) return;
    confirmControllerRef.current?.abort();
    confirmControllerRef.current = null;
    setOpen(false);
    setSurface(null);
  };

  const confirm = async () => {
    if (!confirmationId || sending) return;
    confirmControllerRef.current?.abort();
    const abort = new AbortController();
    confirmControllerRef.current = abort;
    setSending(true);
    setConfirmError('');
    try {
      if (!ctx) throw new Error('录像服务不可用');
      const r = await workbenchApiPost<{ deleted: boolean }>(
        ctx,
        '/api/recordings/delete-confirm',
        { confirmationId },
        { signal: abort.signal },
      );
      if (abort.signal.aborted || !mountedRef.current) return;
      if (!r.ok || !r.data?.deleted) throw new Error(r.error || '删除记录失败');
      setOpen(false);
      setSurface(null);
      onDeleted();
    } catch (e) {
      if (abort.signal.aborted || !mountedRef.current) return;
      setConfirmationId('');
      setConfirmError(e instanceof Error ? e.message : '删除记录失败');
      // Backend consumes the single-use confirmation token on first match; request a fresh token for retry.
      setRequestNonce(n => n + 1);
    } finally {
      if (confirmControllerRef.current === abort) {
        confirmControllerRef.current = null;
      }
      if (mountedRef.current) {
        setSending(false);
      }
    }
  };

  const segmentLabel = segment.displayName || `${formatClockTime(segment.startTime)} – ${formatClockTime(segment.endTime)}`;
  const activeError = confirmError || requestError;

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        className="hg-btn hg-btn-sm"
        aria-expanded={open}
        disabled={sending}
        data-testid={`nvr-forget-btn-${segment.id}`}
        onClick={e => {
          const nextSurface = nvrDialogSurface(e);
          if (!nextSurface) return;
          setConfirmError('');
          setRequestError('');
          setConfirmationId('');
          setRequestNonce(n => n + 1);
          setSurface(nextSurface);
          setOpen(true);
        }}
      >
        删除
      </button>
      {open && surface ? (
        <NvrDialogLayer surface={surface}>
          <HyperGlassModal
            isOpen
            modalId={`nvr-forget-${segment.id}`}
            dialogTestId={`nvr-forget-modal-${segment.id}`}
            title="删除这条录像记录？"
            subtitle={segmentLabel}
            triggerRef={triggerRef}
            closeDisabled={sending}
            onClose={handleClose}
            footer={({ onRequestClose }) => (
              <>
                {requestError && !requesting ? (
                  <button
                    type="button"
                    className="hg-btn"
                    disabled={sending}
                    data-testid={`nvr-forget-retry-${segment.id}`}
                    onClick={() => {
                      setConfirmError('');
                      setRequestNonce(n => n + 1);
                    }}
                  >
                    重新获取确认
                  </button>
                ) : null}
                <button type="button" className="hg-btn" disabled={sending} onClick={onRequestClose}>
                  取消
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-danger"
                  disabled={!confirmationId || requesting || sending}
                  data-testid={`nvr-forget-confirm-${segment.id}`}
                  onClick={() => void confirm()}
                >
                  {sending ? '删除中…' : requesting && !confirmationId ? '准备确认中…' : '确认删除'}
                </button>
              </>
            )}
          >
            <div className="hg-workbench-stack" style={{ gap: 12 }}>
              <p style={{ margin: 0 }}>插件将停止追踪这份录像，NAS 上的原文件会保留。</p>
              {activeError ? (
                <div role="alert" className="hg-modal-danger-box" data-testid={`nvr-forget-error-${segment.id}`}>
                  {activeError}
                </div>
              ) : null}
            </div>
          </HyperGlassModal>
        </NvrDialogLayer>
      ) : null}
    </>
  );
}
