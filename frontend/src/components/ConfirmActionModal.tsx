import React, { useCallback, useEffect, useRef, useState } from 'react';
import { HyperGlassModal } from './HyperGlassModal';
import { ScrollableRegion } from './ScrollableRegion';

export type ConfirmActionResult =
  | void
  | boolean
  | string
  | null
  | { ok: boolean; error?: string | null; silent?: boolean };

export interface ConfirmActionRequest {
  modalId: string;
  title: React.ReactNode;
  subtitle?: React.ReactNode;
  message?: React.ReactNode;
  info?: React.ReactNode;
  warning?: React.ReactNode;
  warningVariant?: 'danger' | 'warn';
  confirmLabel: React.ReactNode;
  busyLabel?: React.ReactNode;
  cancelLabel?: string;
  cancelAutoFocus?: boolean;
  cancelButtonClassName?: string;
  confirmButtonClassName?: string;
  confirmDisabled?: boolean;
  nested?: boolean;
  ariaLabel?: string;
  closeAriaLabel?: string;
  triggerElementId?: string;
  triggerRef?: React.RefObject<HTMLElement | null>;
  dialogTestId?: string;
  backdropTestId?: string;
  closeTestId?: string;
  cancelTestId?: string;
  confirmTestId?: string;
  errorTestId?: string;
  onConfirm: () => Promise<ConfirmActionResult> | ConfirmActionResult;
}

export interface ConfirmActionModalProps {
  isOpen: boolean;
  modalId: string;
  title: React.ReactNode;
  subtitle?: React.ReactNode;
  message?: React.ReactNode;
  info?: React.ReactNode;
  warning?: React.ReactNode;
  warningVariant?: 'danger' | 'warn';
  confirmLabel: React.ReactNode;
  busyLabel?: React.ReactNode;
  cancelLabel?: string;
  cancelAutoFocus?: boolean;
  cancelButtonClassName?: string;
  confirmButtonClassName?: string;
  confirmDisabled?: boolean;
  nested?: boolean;
  ariaLabel?: string;
  busy?: boolean;
  error?: string | null;
  triggerElementId?: string;
  triggerRef?: React.RefObject<HTMLElement | null>;
  closeAriaLabel?: string;
  dialogTestId?: string;
  backdropTestId?: string;
  closeTestId?: string;
  cancelTestId?: string;
  confirmTestId?: string;
  errorTestId?: string;
  onClose: () => void;
  onConfirm: () => void;
}

export interface UseConfirmActionResult {
  requestConfirm: (request: ConfirmActionRequest) => void;
  close: () => void;
  confirm: () => Promise<void>;
  isOpen: boolean;
  busy: boolean;
  error: string | null;
  modalProps: ConfirmActionModalProps;
}

export function isSilentConfirmActionFailure(result: ConfirmActionResult): boolean {
  return Boolean(
    result && typeof result === 'object' && 'ok' in result && result.ok === false && result.silent === true,
  );
}

export function extractConfirmActionError(result: ConfirmActionResult): string | null {
  if (isSilentConfirmActionFailure(result)) {
    return null;
  }
  if (typeof result === 'string') {
    const trimmed = result.trim();
    return trimmed.length > 0 ? trimmed : null;
  }
  if (result === false) {
    return '操作失败，请稍后重试。';
  }
  if (result && typeof result === 'object' && 'ok' in result && result.ok === false) {
    const message = typeof result.error === 'string' ? result.error.trim() : '';
    return message.length > 0 ? message : '操作失败，请稍后重试。';
  }
  return null;
}

export function useConfirmAction(): UseConfirmActionResult {
  const [pending, setPending] = useState<ConfirmActionRequest | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const busyRef = useRef(false);
  const mountedRef = useRef(true);
  const pendingRef = useRef<ConfirmActionRequest | null>(null);
  pendingRef.current = pending;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const requestConfirm = useCallback((request: ConfirmActionRequest) => {
    if (busyRef.current) {
      return;
    }
    setError(null);
    setPending(request);
  }, []);

  const close = useCallback(() => {
    if (busyRef.current) {
      return;
    }
    setError(null);
    setPending(null);
  }, []);

  const confirm = useCallback(async () => {
    const current = pendingRef.current;
    if (!current || busyRef.current) {
      return;
    }
    busyRef.current = true;
    setBusy(true);
    setError(null);
    try {
      const result = await current.onConfirm();
      if (!mountedRef.current) {
        return;
      }
      if (isSilentConfirmActionFailure(result)) {
        return;
      }
      const errMsg = extractConfirmActionError(result);
      if (errMsg) {
        setError(errMsg);
        return;
      }
      setPending(null);
      setError(null);
    } catch (err) {
      if (!mountedRef.current) {
        return;
      }
      const errMsg =
        err instanceof Error && err.message.trim().length > 0
          ? err.message.trim()
          : typeof err === 'string' && err.trim().length > 0
            ? err.trim()
            : '操作失败，请稍后重试。';
      setError(errMsg);
    } finally {
      busyRef.current = false;
      if (mountedRef.current) {
        setBusy(false);
      }
    }
  }, []);

  const modalProps: ConfirmActionModalProps = {
    isOpen: pending !== null,
    modalId: pending?.modalId ?? 'confirm-action-modal',
    title: pending?.title ?? '',
    subtitle: pending?.subtitle,
    message: pending?.message,
    info: pending?.info,
    warning: pending?.warning,
    warningVariant: pending?.warningVariant,
    confirmLabel: pending?.confirmLabel ?? '确认',
    busyLabel: pending?.busyLabel ?? '处理中…',
    cancelLabel: pending?.cancelLabel ?? '取消',
    cancelAutoFocus: pending?.cancelAutoFocus,
    cancelButtonClassName: pending?.cancelButtonClassName,
    confirmButtonClassName: pending?.confirmButtonClassName,
    confirmDisabled: pending?.confirmDisabled,
    nested: pending?.nested,
    ariaLabel: pending?.ariaLabel,
    busy,
    error,
    triggerElementId: pending?.triggerElementId,
    triggerRef: pending?.triggerRef,
    closeAriaLabel: pending?.closeAriaLabel,
    dialogTestId: pending?.dialogTestId,
    backdropTestId: pending?.backdropTestId,
    closeTestId: pending?.closeTestId,
    cancelTestId: pending?.cancelTestId,
    confirmTestId: pending?.confirmTestId,
    errorTestId: pending?.errorTestId,
    onClose: close,
    onConfirm: () => {
      void confirm();
    },
  };

  return {
    requestConfirm,
    close,
    confirm,
    isOpen: pending !== null,
    busy,
    error,
    modalProps,
  };
}

export const ConfirmActionModal: React.FC<ConfirmActionModalProps> = ({
  isOpen,
  modalId,
  title,
  subtitle,
  message,
  info,
  warning,
  warningVariant = 'danger',
  confirmLabel,
  busyLabel = '处理中…',
  cancelLabel = '取消',
  cancelAutoFocus = false,
  cancelButtonClassName = 'hg-btn',
  confirmButtonClassName = 'hg-btn hg-btn-danger-solid',
  confirmDisabled = false,
  nested = false,
  ariaLabel,
  busy = false,
  error = null,
  triggerElementId,
  triggerRef,
  closeAriaLabel,
  dialogTestId = 'confirm-action-dialog',
  backdropTestId = 'confirm-action-backdrop',
  closeTestId = 'confirm-action-close-btn',
  cancelTestId = 'confirm-action-cancel-btn',
  confirmTestId = 'confirm-action-confirm-btn',
  errorTestId = 'confirm-action-error',
  onClose,
  onConfirm,
}) => {
  return (
    <HyperGlassModal
      isOpen={isOpen}
      nested={nested}
      modalId={modalId}
      title={title}
      subtitle={subtitle}
      ariaLabel={ariaLabel}
      triggerElementId={triggerElementId}
      triggerRef={triggerRef}
      closeDisabled={busy}
      closeAriaLabel={closeAriaLabel || '关闭确认弹窗'}
      backdropTestId={backdropTestId}
      dialogTestId={dialogTestId}
      closeTestId={closeTestId}
      onClose={onClose}
      footer={({ onRequestClose }) => (
        <>
          <button
            type="button"
            data-autofocus={cancelAutoFocus ? 'true' : undefined}
            className={cancelButtonClassName}
            disabled={busy}
            onClick={onRequestClose}
            data-testid={cancelTestId}
          >
            {cancelLabel}
          </button>
          <button
            type="button"
            className={confirmButtonClassName}
            disabled={busy || confirmDisabled}
            onClick={onConfirm}
            data-testid={confirmTestId}
          >
            {busy ? busyLabel : confirmLabel}
          </button>
        </>
      )}
    >
      <div className="hg-workbench-stack" style={{ gap: 12 }}>
        {message ? <p style={{ margin: 0 }}>{message}</p> : null}
        {info ? (
          <div className="hg-modal-info-box" style={{ marginTop: 0 }}>
            {info}
          </div>
        ) : null}
        {warning ? (
          <div
            className={warningVariant === 'warn' ? 'hg-modal-warn-box' : 'hg-modal-danger-box'}
            style={{ marginTop: 0 }}
          >
            {warning}
          </div>
        ) : null}
        {error ? (
          <div
            className="hg-modal-danger-box"
            role="alert"
            style={{ marginTop: 0 }}
            data-testid={errorTestId}
          >
            <ScrollableRegion
              as="p"
              label="错误详情"
              className="hg-confirm-action-error-text"
            >
              {error}
            </ScrollableRegion>
          </div>
        ) : null}
      </div>
    </HyperGlassModal>
  );
};
