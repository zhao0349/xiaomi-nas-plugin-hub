import React from 'react';
import { HyperGlassModal } from './HyperGlassModal';

export interface ConfirmCheckIgnoredTarget {
  targetKey: string;
  isHub: boolean;
  triggerElementId?: string;
}

export interface ConfirmCheckIgnoredModalProps {
  target: ConfirmCheckIgnoredTarget | null;
  nested: boolean;
  onClose: () => void;
  onConfirm: (targetKey: string) => void;
}

export const ConfirmCheckIgnoredModal: React.FC<ConfirmCheckIgnoredModalProps> = ({
  target,
  nested,
  onClose,
  onConfirm,
}) => (
  <HyperGlassModal
    isOpen={Boolean(target)}
    modalId="confirm-check-ignored"
    nested={nested}
    triggerElementId={target?.triggerElementId}
    ariaLabel="确认取消永久忽略并检查更新"
    closeAriaLabel="关闭确认"
    title="确认取消永久忽略并检查更新？"
    onClose={onClose}
    footer={
      <>
        <button
          type="button"
          data-autofocus="true"
          className="hg-btn hg-btn-glass"
          onClick={onClose}
        >
          取消
        </button>
        <button
          type="button"
          className="hg-btn hg-btn-primary"
          data-testid="hg-confirm-check-ignored-btn"
          onClick={() => {
            const targetKey = target?.targetKey;
            onClose();
            if (targetKey) {
              onConfirm(targetKey);
            }
          }}
        >
          确认继续
        </button>
      </>
    }
  >
    <p style={{ margin: 0, color: 'var(--text-primary)', lineHeight: 1.55 }}>
      {target?.isHub
        ? '当前 Hub 已配置为永久忽略更新，检查更新将取消这一配置，继续吗？'
        : '当前插件已配置为永久忽略更新，检查更新将取消这一配置，继续吗？'}
    </p>
  </HyperGlassModal>
);
