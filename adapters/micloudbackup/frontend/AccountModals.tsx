import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import './AccountModals.css';
import { ScrollableRegion } from '../../../frontend/src/components/ScrollableRegion';
import { focusIfUninterrupted, getActiveElementInRoot } from '../../../frontend/src/components/useModalKeyboardFocus';
import { buildFieldAriaProps } from '../../../frontend/src/lib/useFormValidation';
import {
  closeReservedXiaomiAuthPopup,
  getXiaomiQrPresentation,
  isQrBackedXiaomiLoginTab,
  navigateReservedXiaomiAuthPopup,
  openXiaomiAuthPopup,
  openXiaomiAuthTab,
  preserveTwofaCodeAfterSelect as sharedPreserveTwofaCodeAfterSelect,
  reserveXiaomiAuthPopup,
  twofaChannelShortLabel as sharedTwofaChannelShortLabel,
  twofaResendDeadline as sharedTwofaResendDeadline,
  XIAOMI_AUTH_URL_RE,
  XIAOMI_LOGIN_TABS,
  xiaomiLoginExpiredMessage,
  XiaomiAccountLoginModal,
  XiaomiLoginFooterPrimaryActions,
  XiaomiLoginImportPanel,
  XiaomiLoginPasswordPanel,
  XiaomiLoginQrPanel,
  XiaomiLoginRedirectPanel,
  type PopupWindowHandle,
  type XiaomiLoginTab,
} from '../../../frontend/src/components/XiaomiAccountLoginModal';
import { detectFrontendHostChannel, type FrontendHostChannel } from '../../../frontend/src/lib/navigation';
import {
  LoginRequestGate,
  passwordAttemptRecovery,
  pollTwofaPushStatus as sharedPollTwofaPushStatus,
  startSerialPolling,
  useXiaomiCredentialLogin,
  type TwofaStatusResp as SharedTwofaStatusResp,
  type XiaomiCredentialFocusTarget,
  type XiaomiCredentialLoginEndpoints,
} from '../../../frontend/src/lib/xiaomiLoginFlow';
import { mcbGet, mcbPost, MiCloudApiError } from './client';
import type { MiCloudAccountSummary } from './types';

type LoginTab = XiaomiLoginTab;

export { LoginRequestGate, passwordAttemptRecovery };

const MICLOUD_CREDENTIAL_ENDPOINTS: XiaomiCredentialLoginEndpoints = {
  passwordStart: 'accounts/login-password/start',
  passwordCancel: 'accounts/login-password/cancel',
  captchaRefresh: 'accounts/login-password/captcha-refresh',
  twofaSelect: 'accounts/login-password/twofa-select',
  twofaStatus: 'accounts/login-password/twofa-status',
  twofaVerify: 'accounts/login-password/verify',
  importCredentials: 'accounts/import-credentials',
};

interface QrStartResp {
  flowId: string;
  status: string;
  qrDataUrl: string;
  loginUrl?: string;
  timeoutSec: number;
}

interface QrStatusResp {
  flowId: string;
  status: 'waiting' | 'scanned' | 'completed' | 'expired' | 'error' | 'cancelled';
  error: string | null;
  account: MiCloudAccountSummary | null;
}

export function activeQrImage(status: string, url: string): string {
  return status === 'waiting' || status === 'scanned' ? url : '';
}

export async function pollQrLoginStatus(flowId: string, get = mcbGet, signal?: AbortSignal): Promise<QrStatusResp | null> {
  try {
    return await get<QrStatusResp>(`accounts/login-qr/status?flowId=${encodeURIComponent(flowId)}`, signal);
  } catch (error) {
    if (error instanceof MiCloudApiError && error.code === 'QR_FLOW_NOT_FOUND') {
      return { flowId, status: 'expired', error: null, account: null };
    }
    return null; // Keep polling on a transient network failure.
  }
}

export const twofaChannelShortLabel = sharedTwofaChannelShortLabel;
export type TwofaStatusResp = SharedTwofaStatusResp<MiCloudAccountSummary>;
export const startLoginStatusPolling = startSerialPolling;

export async function pollTwofaPushStatus(
  flowId: string,
  get = mcbGet,
  signal?: AbortSignal,
): Promise<TwofaStatusResp | null> {
  return sharedPollTwofaPushStatus<MiCloudAccountSummary>(
    flowId,
    MICLOUD_CREDENTIAL_ENDPOINTS.twofaStatus,
    get,
    signal,
  );
}

export const preserveTwofaCodeAfterSelect = sharedPreserveTwofaCodeAfterSelect;
export const twofaResendDeadline = sharedTwofaResendDeadline;

export interface AccountLoginModalProps {
  isOpen: boolean;
  reloginAccount: MiCloudAccountSummary | null;
  onClose: () => void;
  onSuccess: (account: MiCloudAccountSummary) => void;
  hostChannel?: FrontendHostChannel;
}

export function AccountLoginModal({
  isOpen,
  reloginAccount,
  onClose,
  onSuccess,
  hostChannel,
}: AccountLoginModalProps) {
  const channel = useMemo(() => hostChannel ?? detectFrontendHostChannel(), [hostChannel]);
  const [tab, setTab] = useState<LoginTab>('qr');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [errorSeq, setErrorSeq] = useState(0);

  const showError = useCallback((msg: string) => {
    setError(msg);
    setErrorSeq((s) => s + 1);
  }, []);

  const clearError = useCallback(() => {
    setError('');
  }, []);

  // QR / Redirect state
  const [qrFlowId, setQrFlowId] = useState('');
  const [qrDataUrl, setQrDataUrl] = useState('');
  const [redirectUrl, setRedirectUrl] = useState('');
  const [qrStatus, setQrStatus] = useState<string>('');
  const cancelQrPollRef = useRef<(() => void) | null>(null);
  const activeFlowRef = useRef<string>('');
  const qrReqSeqRef = useRef(0);
  const reservedPopupRef = useRef<PopupWindowHandle | null>(null);

  const cancelBtnRef = useRef<HTMLButtonElement | null>(null);
  const captchaInputRef = useRef<HTMLInputElement | null>(null);
  const twofaStackRef = useRef<HTMLDivElement | null>(null);
  const twofaSendBtnRef = useRef<HTMLButtonElement | null>(null);
  const twofaResendBtnRef = useRef<HTMLButtonElement | null>(null);
  const twofaInputRef = useRef<HTMLInputElement | null>(null);
  const pendingFocusRef = useRef<null | XiaomiCredentialFocusTarget>(null);
  const pendingFocusOriginRef = useRef<HTMLElement | null>(null);
  const [focusSeq, setFocusSeq] = useState(0);

  const requestFocus = useCallback((
    target: XiaomiCredentialFocusTarget,
    origin: HTMLElement | null = null,
  ) => {
    pendingFocusRef.current = target;
    pendingFocusOriginRef.current = origin;
    setFocusSeq((s) => s + 1);
  }, []);

  const cred = useXiaomiCredentialLogin<MiCloudAccountSummary>({
    isOpen,
    endpoints: MICLOUD_CREDENTIAL_ENDPOINTS,
    get: mcbGet,
    post: mcbPost,
    reloginAccountId: reloginAccount?.accountId,
    onSuccess,
    onError: showError,
    onClearError: clearError,
    busy,
    onBusyChange: setBusy,
    getFocusOrigin: () => getActiveElementInRoot(cancelBtnRef.current),
    onFocusRequest: requestFocus,
  });

  const stopQrPolling = useCallback((cancelRemote: boolean) => {
    qrReqSeqRef.current += 1;
    cancelQrPollRef.current?.();
    cancelQrPollRef.current = null;
    closeReservedXiaomiAuthPopup(reservedPopupRef.current);
    reservedPopupRef.current = null;
    const fid = activeFlowRef.current;
    activeFlowRef.current = '';
    if (cancelRemote && fid) {
      void mcbPost('accounts/login-qr/cancel', { flowId: fid }).catch(() => {});
    }
  }, []);

  const resetAll = useCallback(() => {
    pendingFocusRef.current = null;
    pendingFocusOriginRef.current = null;
    stopQrPolling(true);
    cred.resetForms();
    setQrFlowId('');
    setQrDataUrl('');
    setRedirectUrl('');
    setQrStatus('');
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing account login credential hook deps; defer auth/account semantics to dedicated review.
  }, [stopQrPolling, cred.resetForms]);

  // Invalidate on the commit that closes or retargets the dialog, before any
  // queued credential response can publish state into a subsequent opening.
  useLayoutEffect(() => () => {
    cred.cancelRequests();
    stopQrPolling(true);
    cred.stopPushPolling();
    cred.cancelPasswordFlowRemote();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing account login cleanup hook deps; defer auth/account semantics to dedicated review.
  }, [isOpen, reloginAccount?.accountId, stopQrPolling, cred.cancelRequests, cred.stopPushPolling, cred.cancelPasswordFlowRemote]);

  useEffect(() => {
    resetAll();
    if (!isOpen) return;
    setTab('qr');
  }, [isOpen, reloginAccount?.accountId, resetAll]);

  useLayoutEffect(() => {
    if (!isOpen || tab !== 'password' || busy) {
      return;
    }
    const target = pendingFocusRef.current;
    if (!target) {
      return;
    }

    const isEnabled = (el: HTMLElement | null): el is HTMLElement =>
      Boolean(el && el.isConnected && !('disabled' in el && (el as HTMLButtonElement | HTMLInputElement).disabled));

    let focusTarget: HTMLElement | null = null;
    if (target === 'captcha') {
      if (!cred.pwFlowId || cred.twofaChannel) {
        pendingFocusRef.current = null;
        return;
      }
      if (cred.captchaUrl && isEnabled(captchaInputRef.current)) {
        focusTarget = captchaInputRef.current;
      }
    } else if (target === 'twofa-enter') {
      if (!cred.twofaChannel) {
        pendingFocusRef.current = null;
        return;
      }
      const selectorBtn = cred.twofaOptions.length > 1
        ? (twofaStackRef.current?.querySelector<HTMLElement>(
            '[role="radiogroup"] [tabindex="0"], [role="tablist"] [tabindex="0"]',
          ) ?? null)
        : null;
      if (isEnabled(selectorBtn)) {
        focusTarget = selectorBtn;
      } else if (!cred.twofaSent && isEnabled(twofaSendBtnRef.current)) {
        focusTarget = twofaSendBtnRef.current;
      } else if (cred.twofaSent && cred.twofaChannel !== 'device_push' && isEnabled(twofaInputRef.current)) {
        focusTarget = twofaInputRef.current;
      } else if (cred.twofaSent && cred.twofaChannel === 'device_push' && cred.waitSec === 0 && isEnabled(twofaResendBtnRef.current)) {
        focusTarget = twofaResendBtnRef.current;
      } else if (isEnabled(cancelBtnRef.current)) {
        focusTarget = cancelBtnRef.current;
      }
    } else if (target === 'twofa-sent') {
      if (!cred.twofaChannel) {
        pendingFocusRef.current = null;
        return;
      }
      if (cred.twofaSent && cred.twofaChannel !== 'device_push' && isEnabled(twofaInputRef.current)) {
        focusTarget = twofaInputRef.current;
      } else if (cred.twofaSent && cred.twofaChannel === 'device_push') {
        focusTarget = cred.waitSec > 0
          ? (isEnabled(cancelBtnRef.current) ? cancelBtnRef.current : null)
          : (isEnabled(twofaResendBtnRef.current) ? twofaResendBtnRef.current : isEnabled(cancelBtnRef.current) ? cancelBtnRef.current : null);
      } else if (!cred.twofaSent && isEnabled(twofaSendBtnRef.current)) {
        focusTarget = twofaSendBtnRef.current;
      } else if (isEnabled(cancelBtnRef.current)) {
        focusTarget = cancelBtnRef.current;
      }
    }

    if (!focusTarget) {
      return;
    }
    const originEl = pendingFocusOriginRef.current;
    pendingFocusRef.current = null;
    pendingFocusOriginRef.current = null;
    focusIfUninterrupted(focusTarget, originEl);
  }, [isOpen, focusSeq, busy, tab, cred.pwFlowId, cred.captchaUrl, cred.twofaChannel, cred.twofaSent, cred.twofaOptions.length, cred.waitSec]);

  const startQr = useCallback(async (mode: 'qr' | 'redirect' = 'qr', popup: PopupWindowHandle | null = null) => {
    stopQrPolling(true);
    reservedPopupRef.current = popup;
    const seq = qrReqSeqRef.current;
    setError('');
    setBusy(true);
    setQrFlowId('');
    setQrDataUrl('');
    setRedirectUrl('');
    setQrStatus('loading');
    try {
      const resp = await mcbPost<QrStartResp>('accounts/login-qr/start', {
        reloginAccountId: reloginAccount?.accountId,
      });
      if (qrReqSeqRef.current !== seq) {
        closeReservedXiaomiAuthPopup(popup);
        void mcbPost('accounts/login-qr/cancel', { flowId: resp.flowId }).catch(() => {});
        return;
      }
      const loginUrl = XIAOMI_AUTH_URL_RE.test(resp.loginUrl || '') ? String(resp.loginUrl) : '';
      if (mode === 'redirect') {
        if (!loginUrl) {
          closeReservedXiaomiAuthPopup(popup);
          reservedPopupRef.current = null;
          setQrStatus('error');
          showError('未能获取有效的小米官方授权链接，请重试。');
          void mcbPost('accounts/login-qr/cancel', { flowId: resp.flowId }).catch(() => {});
          return;
        }
        if (popup) {
          navigateReservedXiaomiAuthPopup(popup, loginUrl);
          reservedPopupRef.current = null;
        } else if (channel === 'desktop_micro_app') {
          openXiaomiAuthTab(loginUrl);
        }
        setRedirectUrl(loginUrl);
      } else {
        setQrDataUrl(resp.qrDataUrl || '');
      }
      setQrFlowId(resp.flowId);
      activeFlowRef.current = resp.flowId;
      setQrStatus('waiting');
      cancelQrPollRef.current = startLoginStatusPolling((signal) => pollQrLoginStatus(resp.flowId, mcbGet, signal), (st) => {
        if (activeFlowRef.current !== resp.flowId || qrReqSeqRef.current !== seq) return;
        setQrStatus(st.status);
        if (st.status === 'completed' && st.account) {
          stopQrPolling(false);
          setRedirectUrl('');
          onSuccess(st.account);
        } else if (st.status === 'expired' || st.status === 'error' || st.status === 'cancelled') {
          stopQrPolling(false);
          setQrFlowId('');
          setQrDataUrl('');
          setRedirectUrl('');
          showError(st.status === 'expired' ? xiaomiLoginExpiredMessage(mode, channel)
            : st.error || (mode === 'redirect' ? '授权登录未完成，请重试。' : '扫码登录未完成，请刷新二维码。'));
        }
      });
    } catch (e) {
      if (qrReqSeqRef.current !== seq) {
        closeReservedXiaomiAuthPopup(popup);
        return;
      }
      closeReservedXiaomiAuthPopup(popup);
      reservedPopupRef.current = null;
      setRedirectUrl('');
      setQrStatus('error');
      showError(e instanceof Error ? e.message : (mode === 'redirect' ? '获取授权链接失败' : '获取二维码失败'));
    } finally {
      if (qrReqSeqRef.current === seq) {
        setBusy(false);
      }
    }
  }, [channel, onSuccess, reloginAccount?.accountId, showError, stopQrPolling]);

  const handleRedirectOpen = useCallback(() => {
    if (redirectUrl && (qrStatus === 'waiting' || qrStatus === 'scanned')) {
      if (channel === 'desktop_micro_app') {
        openXiaomiAuthTab(redirectUrl);
      } else {
        openXiaomiAuthPopup(redirectUrl);
      }
      return;
    }
    const popup = channel === 'lan_browser' ? reserveXiaomiAuthPopup() : null;
    void startQr('redirect', popup);
  }, [channel, qrStatus, redirectUrl, startQr]);

  useEffect(() => {
    if (isOpen && tab === 'qr' && !qrFlowId && !qrStatus) {
      void startQr('qr');
    }
  }, [isOpen, tab, qrFlowId, qrStatus, startQr]);

  const handleTabChange = (next: string) => {
    const nextTab = next as LoginTab;
    if (nextTab === tab) return;
    pendingFocusRef.current = null;
    pendingFocusOriginRef.current = null;
    cred.cancelRequests(true);
    if (tab === 'password') cred.clearPasswordChallenge();
    if (isQrBackedXiaomiLoginTab(tab) || isQrBackedXiaomiLoginTab(nextTab)) {
      stopQrPolling(true);
      setQrFlowId('');
      setQrDataUrl('');
      setRedirectUrl('');
      setQrStatus('');
    }
    setError('');
    setTab(nextTab);
  };

  const handleClose = () => {
    cred.cancelRequests();
    stopQrPolling(true);
    cred.stopPushPolling();
    cred.cancelPasswordFlowRemote();
    onClose();
  };

  const visibleQrImage = activeQrImage(qrStatus, qrDataUrl);
  const qrView = getXiaomiQrPresentation(qrStatus, '已确认，正在获取小米云服务授权…');
  const activeRedirectUrl = (qrStatus === 'waiting' || qrStatus === 'scanned') ? redirectUrl : '';
  const actions = (
    <XiaomiLoginFooterPrimaryActions
      tab={tab}
      hostChannel={channel}
      redirectReady={Boolean(activeRedirectUrl)}
      testIdPrefix="mcb"
      qrBusy={busy}
      redirectBusy={busy && tab === 'redirect'}
      credBusy={busy}
      captchaRefreshing={cred.captchaRefreshing}
      twofaChannel={cred.twofaChannel}
      twofaSent={cred.twofaSent}
      waitSec={cred.waitSec}
      passwordSubmitDisabled={cred.passwordSubmitDisabled}
      twofaSubmitDisabled={cred.twofaSubmitDisabled}
      importSubmitDisabled={cred.importSubmitDisabled}
      importLabel="验证并导入"
      importBusyLabel="校验并保存…"
      onQrRefresh={() => void startQr('qr')}
      onRedirectOpen={handleRedirectOpen}
      onTwofaSelect={(ch) => void cred.handleTwofaSelect(ch)}
      onTwofaVerify={() => void cred.handleTwofaVerify()}
      onPasswordSubmit={() => void cred.handlePasswordSubmit()}
      onImportSubmit={() => void cred.handleImportSubmit()}
      twofaSendBtnRef={twofaSendBtnRef}
      twofaResendBtnRef={twofaResendBtnRef}
    />
  );

  return (
    <XiaomiAccountLoginModal
      isOpen={isOpen}
      modalId="mcb-login-modal"
      title={reloginAccount ? `重新登录：${reloginAccount.nickname}` : '添加小米账号'}
      subtitle="凭据仅存储在 NAS 本地 0600 文件中，支持多账号独立隔离。"
      onClose={handleClose}
      cancelDisabled={busy && tab === 'qr'}
      cancelButtonRef={cancelBtnRef}
      dialogTestId="mcb-login-dialog"
      errorTestId="mcb-login-error"
      error={error}
      errorSequence={errorSeq}
      tabs={XIAOMI_LOGIN_TABS}
      tab={tab}
      onTabChange={handleTabChange}
      actions={actions}
    >
      {tab === 'qr' ? (
        <XiaomiLoginQrPanel
          image={visibleQrImage}
          placeholder={qrView.placeholder}
          statusBadge={qrView.badge}
          statusMessage={qrView.hint}
        />
      ) : null}

      {tab === 'redirect' ? (
        <XiaomiLoginRedirectPanel
          loginUrl={activeRedirectUrl}
          flowKey={qrFlowId}
          statusBadge={qrStatus === 'scanned' ? '已扫码，待确认' : '等待授权中'}
          completionVerb="登录"
          testIdPrefix="mcb"
          hostChannel={channel}
        />
      ) : null}

      {tab === 'password' ? (
        <XiaomiLoginPasswordPanel
          testIdPrefix="mcb"
          busy={busy}
          passwordHint="密码仅用于向小米官方接口计算哈希并换取会话令牌，NAS 不会保存明文密码。"
          accountInput={cred.accountInput}
          passwordInput={cred.passwordInput}
          pwFlowId={cred.pwFlowId}
          captchaUrl={cred.captchaUrl}
          captchaCode={cred.captchaCode}
          captchaRefreshing={cred.captchaRefreshing}
          onAccountChange={cred.handleAccountChange}
          onPasswordChange={cred.handlePasswordChange}
          onCaptchaCodeChange={cred.setCaptchaCode}
          onCaptchaRefresh={() => void cred.handleCaptchaRefresh()}
          onKeyDown={cred.handleCredentialKeyDown}
          twofaChannel={cred.twofaChannel}
          twofaTarget={cred.twofaTarget}
          twofaDevices={cred.twofaDevices}
          twofaOptions={cred.twofaOptions}
          twofaSent={cred.twofaSent}
          twofaPushStatus={cred.twofaPushStatus}
          twofaCode={cred.twofaCode}
          waitSec={cred.waitSec}
          completionVerb="登录"
          onTwofaOptionBrowse={cred.handleTwofaOptionBrowse}
          onTwofaCodeChange={cred.setTwofaCode}
          onTwofaResend={(ch) => void cred.handleTwofaSelect(ch)}
          captchaInputRef={captchaInputRef}
          twofaStackRef={twofaStackRef}
          twofaInputRef={twofaInputRef}
        />
      ) : null}

      {tab === 'import' ? (
        <XiaomiLoginImportPanel
          testIdPrefix="mcb"
          curlPlaceholder="在浏览器登录 i.mi.com 后，复制任意请求的 cURL (bash/cmd/PowerShell) 粘贴到这里"
          manualHint="或手动填写 userId 与 passToken（兼容只导出部分 Cookie 的场景）："
          curlText={cred.curlText}
          manualUid={cred.manualUid}
          manualPassToken={cred.manualPassToken}
          manualDeviceId={cred.manualDeviceId}
          onCurlChange={cred.setCurlText}
          onUidChange={cred.setManualUid}
          onDeviceIdChange={cred.setManualDeviceId}
          onPassTokenChange={cred.setManualPassToken}
        />
      ) : null}
    </XiaomiAccountLoginModal>
  );
}

export interface E2eeUnlockModalProps {
  account: MiCloudAccountSummary | null;
  onClose: () => void;
  onUnlocked: (account: MiCloudAccountSummary) => void;
}

export function E2eeUnlockModal({ account, onClose, onUnlocked }: E2eeUnlockModalProps) {
  const [code, setCode] = useState('');
  const [pushed, setPushed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [errorSeq, setErrorSeq] = useState(0);
  const [codeInvalid, setCodeInvalid] = useState(false);
  const e2eeErrorId = useId();
  const codeInputRef = useRef<HTMLInputElement | null>(null);
  const pendingFocusCodeRef = useRef(false);
  const pendingFocusOriginRef = useRef<HTMLElement | null>(null);
  const [focusSeq, setFocusSeq] = useState(0);

  const showError = useCallback((msg: string) => {
    setError(msg);
    setErrorSeq((s) => s + 1);
  }, []);

  useEffect(() => {
    pendingFocusCodeRef.current = false;
    pendingFocusOriginRef.current = null;
    setCode('');
    setPushed(false);
    setError('');
    setCodeInvalid(false);
    setBusy(false);
  }, [account?.accountId]);

  useLayoutEffect(() => {
    if (!account || busy || !pendingFocusCodeRef.current) {
      return;
    }
    const inputEl = codeInputRef.current;
    if (inputEl && inputEl.isConnected && !inputEl.disabled) {
      const originEl = pendingFocusOriginRef.current;
      pendingFocusCodeRef.current = false;
      pendingFocusOriginRef.current = null;
      focusIfUninterrupted(inputEl, originEl);
    }
  }, [account, busy, focusSeq]);

  const handlePush = async () => {
    if (!account) return;
    const originEl = getActiveElementInRoot(codeInputRef.current);
    setError('');
    setBusy(true);
    try {
      await mcbPost('accounts/e2ee/push', { accountId: account.accountId });
      setPushed(true);
      pendingFocusCodeRef.current = true;
      pendingFocusOriginRef.current = originEl;
      setFocusSeq((s) => s + 1);
    } catch (e) {
      showError(e instanceof Error ? e.message : '推送验证码失败，请重试');
    } finally {
      setBusy(false);
    }
  };

  const handleUnlock = async () => {
    if (!account) return;
    if (!/^\d{6}$/.test(code.trim())) {
      setCodeInvalid(true);
      showError('请输入 6 位数字验证码');
      codeInputRef.current?.focus();
      return;
    }
    setError('');
    setCodeInvalid(false);
    setBusy(true);
    try {
      const resp = await mcbPost<{ account: MiCloudAccountSummary }>('accounts/e2ee/unlock', {
        accountId: account.accountId,
        code: code.trim(),
      });
      onUnlocked(resp.account);
    } catch (e) {
      setCodeInvalid(true);
      showError(e instanceof Error ? e.message : '解锁失败，请核对 6 位验证码');
    } finally {
      setBusy(false);
    }
  };

  return (
    <HyperGlassModal
      isOpen={Boolean(account)}
      modalId="mcb-e2ee-modal"
      title={`解锁端到端加密：${account?.nickname || ''}`}
      subtitle="此账号已开启小米云「高级数据保护」，需通过推送至您小米设备的 6 位验证码获取解密密钥。"
      onClose={onClose}
      dialogTestId="mcb-e2ee-dialog"
      footer={
        <div className="mcb-modal-footer-stack">
          {error ? (
            <div
              key={errorSeq}
              id={e2eeErrorId}
              role="alert"
              className="hg-modal-danger-box mcb-footer-alert is-attention-highlight"
              data-testid="mcb-e2ee-error"
            >
              <ScrollableRegion as="p" label="错误详情" className="mcb-footer-alert-text">
                {error}
              </ScrollableRegion>
            </div>
          ) : null}
          <div className="mcb-modal-footer-actions">
            <button type="button" className="hg-btn" onClick={onClose} disabled={busy}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => void handleUnlock()}
              disabled={busy}
              data-testid="mcb-e2ee-submit-btn"
            >
              {busy ? '正在解锁…' : '验证并解锁'}
            </button>
          </div>
        </div>
      }
    >
      <div className="mcb-form-stack">
        <div className="hg-modal-info-box">
          <strong>第 1 步</strong>：点击下方按钮向您已登录的小米手机或平板推送 6 位验证码。解锁成功后，密钥仅保存在 NAS 本地 0600 状态文件中，仅当云端密钥版本更新时才需再次验证。
        </div>
        <div className="mcb-field-row">
          <button
            type="button"
            className="hg-btn"
            onClick={() => void handlePush()}
            disabled={busy}
            data-testid="mcb-e2ee-push-btn"
          >
            {pushed ? '重新推送 6 位验证码' : '推送 6 位验证码到设备'}
          </button>
          {pushed ? <span className="mcb-badge mcb-badge-success">已推送</span> : null}
        </div>
        <label className="mcb-field">
          <span className="mcb-field-label">第 2 步：输入 6 位数字验证码</span>
          <input
            ref={codeInputRef}
            type="text"
            inputMode="numeric"
            maxLength={6}
            className="hg-input mcb-code-input"
            value={code}
            {...buildFieldAriaProps({ invalid: codeInvalid && Boolean(error), errorId: e2eeErrorId })}
            onChange={(e) => {
              setCode(e.target.value.replace(/\D/g, '').slice(0, 6));
              setCodeInvalid(false);
              if (error) setError('');
            }}
            placeholder="000000"
            data-testid="mcb-e2ee-code-input"
          />
        </label>
      </div>
    </HyperGlassModal>
  );
}
