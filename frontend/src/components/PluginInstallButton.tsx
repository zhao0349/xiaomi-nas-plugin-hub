import React, { useEffect, useId, useRef, useState } from 'react';
import type { OperationSnapshot } from '../lib/operationState';
import { HyperGlassIcon, type HyperGlassIconName } from './HyperGlassIcon';
import { InlineConfirmPopover } from './InlineConfirmPopover';
import { focusIfLost } from './useModalKeyboardFocus';

interface Props {
  pluginName: string;
  label: string;
  icon: HyperGlassIconName;
  inline?: boolean;
  busy: boolean;
  locked: boolean;
  operation?: OperationSnapshot;
  onInstall: () => void;
  onCancel: (operationId: string) => Promise<void>;
}

export const PluginInstallButton: React.FC<Props> = ({
  pluginName, label, icon, inline, busy, locked, operation, onInstall, onCancel,
}) => {
  const downloading = operation?.stage === 'downloading';
  const [confirming, setConfirming] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const restoreFocusAfterCancelRef = useRef(false);
  const popoverLayerId = `plugin-install-confirm-${useId()}`;
  const confirmOpen = downloading && confirming === operation?.operationId;

  useEffect(() => {
    if (!restoreFocusAfterCancelRef.current || cancelling || confirmOpen) {
      return;
    }
    restoreFocusAfterCancelRef.current = false;
    focusIfLost(trigger.current);
    if (typeof window === 'undefined') {
      return;
    }
    const frame = window.requestAnimationFrame(() => {
      focusIfLost(trigger.current);
    });
    return () => window.cancelAnimationFrame(frame);
  }, [cancelling, confirmOpen, downloading, locked]);

  const progressLabel = downloading
    ? `正在下载${operation.percent === null ? '' : ` ${Math.floor(operation.percent)}%`}`
    : operation?.stage === 'installing' ? '正在安装' : '正在准备';
  return (
    <div className={`hg-install-action${inline ? ' is-inline' : ''}`}>
      <button
        ref={trigger}
        type="button"
        className={`hg-btn ${inline ? 'hg-btn-accent hg-btn-inline-version' : 'hg-btn-primary hg-btn-full'}${downloading ? ' is-downloading' : ''}`}
        disabled={cancelling || (locked && !downloading)}
        aria-label={downloading ? `${pluginName} ${progressLabel}，取消安装` : busy ? progressLabel : `${label} ${pluginName}`}
        aria-haspopup={downloading ? 'dialog' : undefined}
        aria-expanded={downloading ? confirmOpen : undefined}
        onClick={() => downloading ? setConfirming(operation.operationId) : onInstall()}
      >
        <HyperGlassIcon name={busy ? 'spinner' : icon} size={inline ? 14 : 16} className={busy ? 'hg-spin' : undefined} />
        <span className="hg-install-action-label">{busy ? progressLabel : label}</span>
        {downloading && <span className="hg-install-action-cancel">取消安装</span>}
      </button>
      <InlineConfirmPopover
        isOpen={confirmOpen}
        layerId={popoverLayerId}
        ariaLabel={`取消安装${pluginName}`}
        triggerRef={trigger}
        disabled={cancelling}
        onDismiss={() => setConfirming(null)}
      >
        {({ dismiss }) => (
          <>
            <strong>取消安装「{pluginName}」？</strong>
            <span>已下载的临时文件将被删除。</span>
            <div className="hg-install-confirm-actions">
              <button
                type="button"
                className="hg-btn hg-btn-glass"
                data-autofocus="true"
                disabled={cancelling}
                onClick={dismiss}
              >
                继续下载
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-danger"
                disabled={cancelling}
                onClick={async () => {
                  if (!operation) return;
                  restoreFocusAfterCancelRef.current = true;
                  setCancelling(true);
                  try { await onCancel(operation.operationId); }
                  finally { setConfirming(null); setCancelling(false); }
                }}
              >
                {cancelling ? '正在取消' : '确认取消'}
              </button>
            </div>
          </>
        )}
      </InlineConfirmPopover>
    </div>
  );
};
