import type { ReactNode, Ref } from 'react';
import { HyperGlassModal } from './HyperGlassModal';
import { ScrollableRegion } from './ScrollableRegion';
import {
  SegmentedControl,
  SegmentedTabPanel,
  type SegmentedOption,
} from './SegmentedControl';

export {
  XIAOMI_AUTH_URL_RE,
  XIAOMI_LOGIN_TABS,
  acceptLoginEnter,
  closeReservedXiaomiAuthPopup,
  copyTextToClipboard,
  getXiaomiQrPresentation,
  isQrBackedXiaomiLoginTab,
  navigateReservedXiaomiAuthPopup,
  openXiaomiAuthPopup,
  openXiaomiAuthTab,
  preserveTwofaCodeAfterSelect,
  reserveXiaomiAuthPopup,
  selectElementText,
  twofaChannelShortLabel,
  twofaResendDeadline,
  xiaomiLoginExpiredMessage,
} from './xiaomiLoginHelpers';
export type {
  CopyTextToClipboardOptions,
  PopupWindowDocument,
  PopupWindowHandle,
  SelectElementTextOptions,
  XiaomiLoginTab,
  XiaomiQrPresentation,
  XiaomiTwofaChannel,
  XiaomiTwofaChannelOption,
} from './xiaomiLoginHelpers';
export {
  XiaomiLoginCaptchaField,
  XiaomiLoginFooterPrimaryActions,
  XiaomiLoginImportPanel,
  XiaomiLoginPasswordPanel,
  XiaomiLoginQrPanel,
  XiaomiLoginRedirectPanel,
  XiaomiLoginStatusBadge,
} from './XiaomiLoginPanels';
export type {
  XiaomiLoginFooterActionsProps,
  XiaomiLoginImportPanelProps,
  XiaomiLoginPasswordPanelProps,
  XiaomiLoginRedirectPanelProps,
} from './XiaomiLoginPanels';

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
  cancelButtonRef?: Ref<HTMLButtonElement>;
  tabs: ReadonlyArray<SegmentedOption>;
  tab: string;
  onTabChange: (next: string) => void;
  children: ReactNode;
  actions: ReactNode;
}

/** Controlled presentation only: callers own their session, state and transport. */
export function XiaomiAccountLoginModal({
  isOpen, modalId, title, subtitle, triggerElementId, dialogTestId, errorTestId, error, errorSequence, onClose,
  cancelDisabled, cancelButtonRef, tabs, tab, onTabChange, children, actions,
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
              <ScrollableRegion as="p" label="错误详情" className="xiaomi-login-alert-text">
                {error}
              </ScrollableRegion>
            </div>
          ) : null}
          <div className="xiaomi-login-actions">
            <button ref={cancelButtonRef} type="button" className="hg-btn" onClick={onClose} disabled={cancelDisabled}>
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
            {tabs.map((item) => {
              const isActive = item.id === tab;
              return (
                <SegmentedTabPanel
                  key={item.id}
                  idPrefix={modalId}
                  optionId={item.id}
                  hidden={!isActive}
                >
                  {isActive ? children : null}
                </SegmentedTabPanel>
              );
            })}
          </>
        ) : (
          children
        )}
      </div>
    </HyperGlassModal>
  );
}
