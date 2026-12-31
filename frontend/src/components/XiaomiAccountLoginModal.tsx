import type { KeyboardEvent, ReactNode } from 'react';
import { HyperGlassModal } from './HyperGlassModal';
import {
  SegmentedControl,
  SegmentedTabPanel,
  type SegmentedOption,
} from './SegmentedControl';

interface XiaomiAccountLoginModalProps {
  isOpen: boolean;
  modalId: string;
  title: ReactNode;
  subtitle?: ReactNode;
  triggerElementId?: string;
  dialogTestId?: string;
  errorTestId?: string;
  error: string;
  errorSequence: number;
  onClose: () => void;
  cancelDisabled?: boolean;
  tabs: ReadonlyArray<SegmentedOption>;
  tab: string;
  onTabChange: (next: string) => void;
  children: ReactNode;
  actions: ReactNode;
}

/** Controlled presentation only: callers own their session, state and transport. */
export function XiaomiAccountLoginModal({
  isOpen, modalId, title, subtitle, triggerElementId, dialogTestId, errorTestId, error, errorSequence, onClose,
  cancelDisabled, tabs, tab, onTabChange, children, actions,
}: XiaomiAccountLoginModalProps) {
  return (
    <HyperGlassModal
      isOpen={isOpen}
      modalId={modalId}
      title={title}
      subtitle={subtitle}
      triggerElementId={triggerElementId}
      onClose={onClose}
      dialogTestId={dialogTestId}
      footer={(
        <div className="xiaomi-login-footer">
          {error ? (
            <div
              key={errorSequence}
              role="alert"
              className="hg-modal-danger-box xiaomi-login-alert is-attention-highlight"
              data-testid={errorTestId}
            >
              <p className="xiaomi-login-alert-text">{error}</p>
            </div>
          ) : null}
          <div className="xiaomi-login-actions">
            <button type="button" className="hg-btn" onClick={onClose} disabled={cancelDisabled}>
              取消
            </button>
            {actions}
          </div>
        </div>
      )}
    >
      <div className="xiaomi-login-form">
        {tabs.length > 1 ? (
          <>
            <SegmentedControl
              role="tablist"
              idPrefix={modalId}
              options={tabs}
              value={tab}
              onChange={onTabChange}
              ariaLabel="登录方式"
            />
            <SegmentedTabPanel idPrefix={modalId} optionId={tab}>
              {children}
            </SegmentedTabPanel>
          </>
        ) : (
          children
        )}
      </div>
    </HyperGlassModal>
  );
}

interface XiaomiLoginQrPanelProps {
  image: string;
  imageAlt?: string;
  onImageError?: () => void;
  fallback?: ReactNode;
  placeholder: string;
  statusMessage: string;
  children?: ReactNode;
}

export function XiaomiLoginQrPanel({
  image, imageAlt = '小米账号登录二维码', onImageError, fallback, placeholder, statusMessage, children,
}: XiaomiLoginQrPanelProps) {
  return (
    <div className="xiaomi-login-qr">
      {image ? <img className="xiaomi-login-qr-img" src={image} alt={imageAlt} onError={onImageError} /> : (
        fallback ?? <p className="xiaomi-login-hint">{placeholder}</p>
      )}
      <p className="xiaomi-login-hint" role="status">{statusMessage}</p>
      {children}
    </div>
  );
}

interface XiaomiLoginCaptchaFieldProps {
  image: string;
  code: string;
  busy: boolean;
  refreshing: boolean;
  onRefresh: () => void;
  onCodeChange: (code: string) => void;
  onKeyDown: (event: KeyboardEvent<HTMLInputElement>) => void;
  refreshTestId?: string;
  inputTestId?: string;
}

export function XiaomiLoginCaptchaField({
  image, code, busy, refreshing, onRefresh, onCodeChange, onKeyDown, refreshTestId, inputTestId,
}: XiaomiLoginCaptchaFieldProps) {
  return (
    <div className="xiaomi-login-field">
      <span className="xiaomi-login-label">图形验证码</span>
      <div className="xiaomi-login-captcha-row">
        <button
          type="button"
          className="hg-btn xiaomi-login-captcha-refresh"
          onClick={onRefresh}
          disabled={busy}
          title="点击刷新验证码"
          aria-label={image ? '点击刷新验证码' : '点击重试获取图形验证码'}
          data-testid={refreshTestId}
        >
          {image ? <img className="xiaomi-login-captcha-img" src={image} alt="" /> : (
            <span>{refreshing ? '刷新中…' : '点击重试'}</span>
          )}
        </button>
        <input
          type="text"
          className="hg-input"
          value={code}
          onChange={(e) => onCodeChange(e.target.value)}
          onKeyDown={onKeyDown}
          placeholder="输入图中字符"
          aria-label="图形验证码"
          autoComplete="off"
          disabled={busy || !image}
          data-testid={inputTestId}
        />
      </div>
      {refreshing ? <p className="xiaomi-login-hint" role="status">正在获取新的图形验证码…</p> : null}
    </div>
  );
}

export function acceptLoginEnter(event: KeyboardEvent<HTMLInputElement>): boolean {
  if (
    event.key !== 'Enter' || event.defaultPrevented
    || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey
    || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229
  ) return false;
  event.preventDefault();
  return !event.repeat;
}
