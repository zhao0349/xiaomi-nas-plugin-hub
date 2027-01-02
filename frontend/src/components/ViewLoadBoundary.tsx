import React, { Suspense } from 'react';
import { HyperGlassIcon } from './HyperGlassIcon';
import { HyperGlassModal } from './HyperGlassModal';

export interface ViewLoadBoundaryProps {
  /** 'modal' renders loading & error states inside HyperGlassModal; 'inline' renders inside an existing shell. */
  mode?: 'modal' | 'inline';
  modalId?: string;
  title: string;
  loadingText?: string;
  triggerElementId?: string;
  onClose?: () => void;
  onReload?: () => void;
  children: React.ReactNode;
}

interface ViewLoadBoundaryState {
  hasError: boolean;
}

/**
 * Isolates dynamic-import failures for lazy secondary views so a missing/stale
 * chunk never crashes the Hub Store root, while giving delayed modal chunks a
 * focus-trapped, Escape-cancellable loading shell.
 */
export class ViewLoadBoundary extends React.Component<
  ViewLoadBoundaryProps,
  ViewLoadBoundaryState
> {
  state: ViewLoadBoundaryState = { hasError: false };

  static getDerivedStateFromError(): ViewLoadBoundaryState {
    return { hasError: true };
  }

  private handleClose = (): void => {
    if (this.state.hasError) {
      this.setState({ hasError: false });
    }
    this.props.onClose?.();
  };

  private handleReload = (): void => {
    if (this.props.onReload) {
      this.props.onReload();
      return;
    }
    if (typeof window !== 'undefined') {
      window.location.reload();
    }
  };

  render(): React.ReactNode {
    const {
      mode = 'modal',
      modalId = 'lazy-view',
      title,
      loadingText,
      triggerElementId,
      onClose,
      children,
    } = this.props;

    if (this.state.hasError) {
      const errorBody = (
        <div
          className="hg-modal-danger-box"
          role="alert"
          data-testid={mode === 'inline' ? 'hg-view-load-error' : undefined}
          style={{ marginTop: 0 }}
        >
          <div style={{ fontWeight: 600 }}>界面组件加载失败</div>
          <div style={{ marginTop: 4, lineHeight: 1.55 }}>
            页面静态资源可能已随系统升级更新，或当前网络暂时中断。请关闭此窗口继续浏览，或刷新页面后重试。
          </div>
          {mode === 'inline' ? (
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 12, flexWrap: 'wrap' }}>
              {onClose ? (
                <button
                  type="button"
                  className="hg-btn hg-btn-glass"
                  data-testid="hg-view-load-error-dismiss"
                  onClick={this.handleClose}
                >
                  关闭
                </button>
              ) : null}
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                data-testid="hg-view-load-error-reload"
                onClick={this.handleReload}
              >
                刷新页面
              </button>
            </div>
          ) : null}
        </div>
      );

      if (mode === 'inline') {
        return errorBody;
      }

      return (
        <HyperGlassModal
          isOpen
          modalId={`${modalId}-load-error`}
          title={title}
          triggerElementId={triggerElementId}
          dialogTestId="hg-view-load-error"
          closeTestId="hg-view-load-error-close"
          onClose={this.handleClose}
          footer={({ onRequestClose }) => (
            <>
              {onClose ? (
                <button
                  type="button"
                  data-autofocus="true"
                  className="hg-btn hg-btn-glass"
                  data-testid="hg-view-load-error-dismiss"
                  onClick={onRequestClose}
                >
                  关闭
                </button>
              ) : null}
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                data-testid="hg-view-load-error-reload"
                onClick={this.handleReload}
              >
                刷新页面
              </button>
            </>
          )}
        >
          {errorBody}
        </HyperGlassModal>
      );
    }

    const fallback =
      mode === 'inline' ? (
        <div
          className="hg-loading-box"
          role="status"
          aria-live="polite"
          aria-busy="true"
          style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '16px 0' }}
        >
          <HyperGlassIcon name="spinner" size={18} className="hg-spin" />
          <span>{loadingText || '正在加载界面…'}</span>
        </div>
      ) : (
        <HyperGlassModal
          isOpen
          modalId={`${modalId}-loading`}
          title={title}
          triggerElementId={triggerElementId}
          dialogTestId="hg-view-load-pending"
          closeTestId="hg-view-load-pending-close"
          onClose={this.handleClose}
          footer={({ onRequestClose }) =>
            onClose ? (
              <button
                type="button"
                data-autofocus="true"
                className="hg-btn hg-btn-glass"
                data-testid="hg-view-load-pending-cancel"
                onClick={onRequestClose}
              >
                取消
              </button>
            ) : null
          }
        >
          <div
            style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '12px 0' }}
            role="status"
            aria-live="polite"
            aria-busy="true"
          >
            <HyperGlassIcon name="spinner" size={18} className="hg-spin" />
            <span>{loadingText || '正在加载窗口…'}</span>
          </div>
        </HyperGlassModal>
      );

    return <Suspense fallback={fallback}>{children}</Suspense>;
  }
}
