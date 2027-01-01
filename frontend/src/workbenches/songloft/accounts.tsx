import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { useToast } from '../../components/NotificationCenterProvider';
import {
  closeReservedXiaomiAuthPopup,
  getXiaomiQrPresentation,
  isQrBackedXiaomiLoginTab,
  navigateReservedXiaomiAuthPopup,
  openXiaomiAuthPopup as sharedOpenXiaomiAuthPopup,
  openXiaomiAuthTab,
  reserveXiaomiAuthPopup,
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
} from '../../components/XiaomiAccountLoginModal';
import { detectFrontendHostChannel, type FrontendHostChannel } from '../../lib/navigation';
import { encodeQrMatrix } from '../../lib/qrSvg';
import {
  useXiaomiCredentialLogin,
  type XiaomiCredentialLoginEndpoints,
} from '../../lib/xiaomiLoginFlow';
import { post, read, SongloftApiError, useRead, type SongloftAccountList } from './client';
import { BindingAttempt } from './bindingAttempt';

interface Login { accountId: string; loginUrl: string; qrUrl: string }

type LoginTab = XiaomiLoginTab;

const SONGLOFT_CREDENTIAL_ENDPOINTS: XiaomiCredentialLoginEndpoints = {
  passwordStart: 'auth/password/start',
  passwordCancel: 'auth/password/cancel',
  captchaRefresh: 'auth/password/captcha-refresh',
  twofaSelect: 'auth/password/twofa-select',
  twofaStatus: 'auth/password/twofa-status',
  twofaVerify: 'auth/password/verify',
  importCredentials: 'auth/import',
};

const SONGLOFT_RECOVERY_MESSAGES = {
  refresh: '（验证码状态未知，请先刷新验证码再继续；也可关闭窗口查看账号是否已绑定。）',
  checkAccount: '（登录结果未知，请先关闭窗口查看账号列表，确认未绑定后再登录。）',
};

export const openXiaomiAuthPopup = sharedOpenXiaomiAuthPopup;

export function SongloftLoginCode({
  login,
  onInvalid,
  qrStatus = 'waiting',
}: {
  login: Login;
  onInvalid: () => void;
  qrStatus?: string;
}) {
  const [imageFailed, setImageFailed] = useState(false);
  const image = login.qrUrl && !imageFailed;
  const link = login.loginUrl;
  const matrix = useMemo(() => !image && link ? encodeQrMatrix(link) : null, [image, link]);
  const view = getXiaomiQrPresentation(qrStatus, '已确认，正在获取音箱服务授权…');

  return (
    <XiaomiLoginQrPanel
      image={image ? login.qrUrl : ''}
      imageAlt="小米账号登录二维码"
      onImageError={() => link ? setImageFailed(true) : onInvalid()}
      fallback={matrix ? (
        <svg className="xiaomi-login-qr-img" viewBox={`-4 -4 ${matrix.length + 8} ${matrix.length + 8}`}
          aria-label="小米账号登录二维码" role="img" shapeRendering="crispEdges">
          <path fill="#111" d={matrix.flatMap((row, y) => row.map((on, x) => on ? `M${x} ${y}h1v1h-1z` : '')).join('')} />
        </svg>
      ) : null}
      placeholder={view.placeholder}
      statusBadge={view.badge}
      statusMessage={view.hint}
    />
  );
}

export function SongloftAccounts({
  revision, onRefresh, onLogout, hostChannel,
}: {
  revision: number;
  onRefresh: () => void;
  onLogout: (accountId: string) => void;
  hostChannel?: FrontendHostChannel;
}) {
  const { data, error: readError } = useRead<SongloftAccountList>('accounts', revision);
  const channel = useMemo(() => hostChannel ?? detectFrontendHostChannel(), [hostChannel]);
  const toast = useToast();
  const bindButtonRef = useRef<HTMLButtonElement>(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [logoutTarget, setLogoutTarget] = useState<{ id: string; name: string } | null>(null);
  const [logoutBusy, setLogoutBusy] = useState(false);
  const [logoutError, setLogoutError] = useState('');
  const [tab, setTab] = useState<LoginTab>('qr');
  const [login, setLogin] = useState<Login | null>(null);
  const [qrStatus, setQrStatus] = useState<string>('');
  const attemptRef = useRef<BindingAttempt | null>(null);
  const reservedPopupRef = useRef<PopupWindowHandle | null>(null);
  const qrRequestSeqRef = useRef(0);
  const noticeEpochRef = useRef(0);
  const needsRefreshOnCloseRef = useRef(false);
  const [qrBusy, setQrBusy] = useState(false);
  const [qrError, setQrError] = useState('');
  const [cancelling, setCancelling] = useState(false);
  const [progress, setProgress] = useState('');
  const [pollError, setPollError] = useState('');
  const [errorSequence, setErrorSequence] = useState(0);

  const [credError, setCredError] = useState('');

  const accounts = data?.accounts.filter(account => account.loggedIn) || [];

  const showCredError = useCallback((msg: string) => {
    setCredError(msg);
    setErrorSequence(seq => seq + 1);
  }, []);

  const clearCredError = useCallback(() => {
    setCredError('');
  }, []);

  const closePopup = useCallback(() => {
    closeReservedXiaomiAuthPopup(reservedPopupRef.current);
    reservedPopupRef.current = null;
  }, []);

  const completeBindingRef = useRef<() => void>(() => {});
  const cred = useXiaomiCredentialLogin<{ id: string; name: string; loggedIn: boolean }>({
    isOpen: modalOpen,
    endpoints: SONGLOFT_CREDENTIAL_ENDPOINTS,
    get: read,
    post,
    onSuccess: () => completeBindingRef.current(),
    onError: showCredError,
    onClearError: clearCredError,
    abortBindingRequests: false,
    onUncertainOutcome: () => { needsRefreshOnCloseRef.current = true; },
    onSettledAfterCancel: onRefresh,
    recoveryMessages: SONGLOFT_RECOVERY_MESSAGES,
  });

  const completeBinding = useCallback(() => {
    noticeEpochRef.current += 1;
    needsRefreshOnCloseRef.current = false;
    closePopup();
    cred.completeFlow();
    setModalOpen(false);
    setLogin(null);
    setQrStatus('');
    setQrBusy(false);
    setQrError('');
    setCancelling(false);
    setPollError('');
    setProgress('小米账号已绑定。');
    onRefresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing account binding callback deps; defer auth/account semantics to dedicated review.
  }, [closePopup, cred.completeFlow, onRefresh]);
  completeBindingRef.current = completeBinding;

  useLayoutEffect(() => () => {
    cred.cancelRequests();
    closePopup();
    cred.stopPushPolling();
    cred.cancelPasswordFlowRemote();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing account binding cleanup deps; defer auth/account semantics to dedicated review.
  }, [modalOpen, closePopup, cred.cancelRequests, cred.stopPushPolling, cred.cancelPasswordFlowRemote]);

  useEffect(() => () => {
    qrRequestSeqRef.current += 1;
    closePopup();
    const attempt = attemptRef.current;
    attemptRef.current = null;
    if (attempt) void attempt.cancel().then(onRefresh);
    cred.cancelRequests();
    cred.stopPushPolling();
    cred.cancelPasswordFlowRemote();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Unmount-only cleanup for active QR and password flows.
  }, []);

  const stopWaiting = async (attempt: BindingAttempt, problem?: string, nextQrStatus = 'error') => {
    if (attemptRef.current !== attempt || attempt.signal.aborted) return;
    const epoch = noticeEpochRef.current;
    closePopup();
    setCancelling(true);
    setLogin(null);
    setQrStatus(nextQrStatus);
    setProgress('正在结束扫码并核对绑定状态…');
    const acknowledged = await attempt.cancel();
    if (attemptRef.current === attempt) {
      attemptRef.current = null;
      setCancelling(false);
    }
    onRefresh();
    if (noticeEpochRef.current !== epoch) return;
    if (problem) {
      setPollError(problem);
      setErrorSequence(seq => seq + 1);
    }
    setProgress(acknowledged === null ? '已取消获取二维码。' : acknowledged
      ? '已停止等待扫码。如果手机已确认授权，请以重新读取的绑定列表为准。'
      : '未收到取消确认，账号是否已绑定请以重新读取的列表为准。');
  };

  useEffect(() => {
    const attempt = attemptRef.current;
    if (!login || !attempt || attempt.signal.aborted) return;
    let timer: number;
    const poll = async () => {
      try {
        const result = await post<{ state: string; message: string; errorCode?: string }>('auth/poll', { accountId: login.accountId }, attempt.signal);
        if (attempt.signal.aborted || attemptRef.current !== attempt) return;
        if (result.state === 'waiting' || result.state === 'scanned') {
          const isConfirming = (result.message || '').includes('已确认');
          setQrStatus(isConfirming ? 'confirming' : result.state);
          timer = window.setTimeout(poll, 1800);
          return;
        }
        attempt.finish();
        attemptRef.current = null;
        closePopup();
        setLogin(null);
        if (result.state === 'success') {
          completeBinding();
        } else {
          onRefresh();
          setQrStatus(result.state === 'expired' ? 'expired' : 'error');
          setProgress('');
          setPollError(result.state === 'expired' ? xiaomiLoginExpiredMessage(tab, channel)
            : result.message || (tab === 'redirect' ? '授权未完成，请重试。' : '扫码未完成，请重新绑定。'));
          setErrorSequence(seq => seq + 1);
        }
      } catch (e) {
        if (attempt.signal.aborted || attemptRef.current !== attempt) return;
        await stopWaiting(attempt, e instanceof Error ? e.message : '无法获取绑定结果。', 'error');
      }
    };
    timer = window.setTimeout(poll, 1000);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Polling lifecycle is strictly keyed to the active login attempt.
  }, [login]);

  function startQrAttempt(mode: 'qr' | 'redirect' = 'qr', popup: PopupWindowHandle | null = null, force = false) {
    if (attemptRef.current || (!force && (qrBusy || cancelling))) {
      closeReservedXiaomiAuthPopup(popup);
      return;
    }
    const seq = ++qrRequestSeqRef.current;
    reservedPopupRef.current = popup;
    setQrBusy(true);
    setQrError('');
    setPollError('');
    setLogin(null);
    setQrStatus('loading');
    setProgress('');
    setErrorSequence(s => s + 1);
    const attempt = new BindingAttempt(accountId => post('auth/cancel', { accountId }));
    attemptRef.current = attempt;
    void (async () => {
      try {
        const code = await post<Login>('auth/qrcode');
        if (!code.accountId) throw new Error('扫码会话创建失败，请重试。');
        if (!attempt.attach(code.accountId) || attemptRef.current !== attempt || qrRequestSeqRef.current !== seq) {
          closeReservedXiaomiAuthPopup(popup);
          return;
        }
        const qrUrl = /^data:image\/(?:png|jpeg|gif);base64,./.test(code.qrUrl) ? code.qrUrl : '';
        const loginUrl = XIAOMI_AUTH_URL_RE.test(code.loginUrl) ? code.loginUrl : '';
        if (mode === 'redirect') {
          if (!loginUrl) {
            await stopWaiting(attempt, '未能获取有效的小米官方授权链接，请重试。', 'error');
            return;
          }
          if (popup) {
            navigateReservedXiaomiAuthPopup(popup, loginUrl);
            reservedPopupRef.current = null;
          } else if (channel === 'desktop_micro_app') {
            openXiaomiAuthTab(loginUrl);
          }
        } else if (!qrUrl && !loginUrl) {
          await stopWaiting(attempt, '无法获取有效的二维码，请重试。', 'error');
          return;
        }
        setLogin({ accountId: code.accountId, qrUrl, loginUrl });
        setQrStatus('waiting');
      } catch (e) {
        if (attemptRef.current !== attempt || attempt.signal.aborted || qrRequestSeqRef.current !== seq) {
          closeReservedXiaomiAuthPopup(popup);
          return;
        }
        closePopup();
        attempt.finish();
        attemptRef.current = null;
        setLogin(null);
        setQrStatus('error');
        setProgress('');
        setQrError(e instanceof Error ? e.message : '请求失败，请重试。');
        setErrorSequence(s => s + 1);
      } finally {
        if (qrRequestSeqRef.current === seq) setQrBusy(false);
      }
    })();
  }

  const refreshQrAttempt = () => {
    const existing = attemptRef.current;
    if (existing) {
      const seq = ++qrRequestSeqRef.current;
      closePopup();
      attemptRef.current = null;
      setLogin(null);
      setQrStatus('loading');
      setQrError('');
      setPollError('');
      setQrBusy(true);
      void existing.cancel().then(() => {
        if (qrRequestSeqRef.current !== seq) return;
        setQrBusy(false);
        startQrAttempt('qr', null, true);
      });
      return;
    }
    startQrAttempt('qr');
  };

  const handleRedirectOpen = () => {
    if (login?.loginUrl && (qrStatus === 'waiting' || qrStatus === 'scanned' || qrStatus === 'confirming')) {
      if (channel === 'desktop_micro_app') {
        openXiaomiAuthTab(login.loginUrl);
      } else {
        openXiaomiAuthPopup(login.loginUrl);
      }
      return;
    }
    const popup = channel === 'lan_browser' ? reserveXiaomiAuthPopup() : null;
    startQrAttempt('redirect', popup);
  };

  function startLogin() {
    if (attemptRef.current || qrBusy || cancelling) return;
    noticeEpochRef.current += 1;
    needsRefreshOnCloseRef.current = false;
    cred.resetForms();
    setQrError('');
    setPollError('');
    setQrStatus('');
    setTab('qr');
    setModalOpen(true);
    startQrAttempt('qr');
  }

  const handleTabChange = (next: string) => {
    const nextTab = next as LoginTab;
    if (nextTab === tab) return;
    cred.cancelRequests(true);
    setCredError('');
    setPollError('');
    setQrError('');
    if (tab === 'password') cred.clearPasswordChallenge(true);
    if (isQrBackedXiaomiLoginTab(tab) || isQrBackedXiaomiLoginTab(nextTab)) {
      noticeEpochRef.current += 1;
      qrRequestSeqRef.current += 1;
      closePopup();
      setQrBusy(false);
      setCancelling(false);
      setLogin(null);
      setQrStatus('');
      setProgress('');
      const attempt = attemptRef.current;
      attemptRef.current = null;
      if (attempt) void attempt.cancel().then(() => onRefresh());
    }
    setTab(nextTab);
    if (nextTab === 'qr' && modalOpen) {
      startQrAttempt('qr', null, true);
    }
  };

  const closeModal = () => {
    const shouldRefresh = needsRefreshOnCloseRef.current || (cred.twofaChannel === 'device_push' && cred.twofaSent);
    needsRefreshOnCloseRef.current = false;
    qrRequestSeqRef.current += 1;
    closePopup();
    setQrBusy(false);
    setQrError('');
    setModalOpen(false);
    setPollError('');
    cred.resetForms();
    const attempt = attemptRef.current;
    if (attempt) void stopWaiting(attempt, undefined, '');
    else if (shouldRefresh) onRefresh();
  };

  const modalError = isQrBackedXiaomiLoginTab(tab) ? (qrError || pollError) : credError;
  const triggerLabel = cancelling
    ? '正在核对…'
    : (qrBusy && modalOpen && isQrBackedXiaomiLoginTab(tab))
      ? (tab === 'redirect' ? '正在获取授权链接…' : '正在获取二维码…')
      : accounts.length ? '绑定其他账号' : '绑定小米账号';

  const qrView = getXiaomiQrPresentation(qrStatus, '已确认，正在获取音箱服务授权…');
  const activeRedirectUrl = (qrStatus === 'waiting' || qrStatus === 'scanned' || qrStatus === 'confirming')
    ? (login?.loginUrl || '') : '';

  const actions = (
    <XiaomiLoginFooterPrimaryActions
      tab={tab}
      hostChannel={channel}
      redirectReady={Boolean(activeRedirectUrl)}
      testIdPrefix="sl"
      qrBusy={qrBusy || cancelling}
      redirectBusy={(qrBusy || cancelling) && tab === 'redirect'}
      credBusy={cred.busy}
      captchaRefreshing={cred.captchaRefreshing}
      twofaChannel={cred.twofaChannel}
      twofaSent={cred.twofaSent}
      waitSec={cred.waitSec}
      passwordSubmitDisabled={cred.passwordSubmitDisabled}
      twofaSubmitDisabled={cred.twofaSubmitDisabled}
      importSubmitDisabled={cred.importSubmitDisabled}
      importLabel="验证并绑定"
      importBusyLabel="校验并绑定…"
      onQrRefresh={refreshQrAttempt}
      onRedirectOpen={handleRedirectOpen}
      onTwofaSelect={(ch) => void cred.handleTwofaSelect(ch)}
      onTwofaVerify={() => void cred.handleTwofaVerify()}
      onPasswordSubmit={() => void cred.handlePasswordSubmit()}
      onImportSubmit={() => void cred.handleImportSubmit()}
    />
  );

  const handleConfirmLogout = async () => {
    if (!logoutTarget || logoutBusy) return;
    const target = logoutTarget;
    setLogoutBusy(true);
    setLogoutError('');
    let message = '已退出小米账号。';
    try {
      await post<{ accountId: string; loggedOut: boolean }>('auth/logout', { accountId: target.id });
    } catch (e) {
      if (!(e instanceof SongloftApiError && e.code === 'ACCOUNT_NOT_FOUND')) {
        setLogoutError(e instanceof Error ? e.message : '退出登录失败，请稍后重试');
        return;
      }
      message = '该小米账号已退出。';
    } finally {
      setLogoutBusy(false);
    }
    onLogout(target.id);
    setLogoutTarget(null);
    setProgress(message);
    toast(message);
    onRefresh();
  };

  return <div className="sl-form">
    <h3>小米账号</h3>
    <p>{readError ? '暂时无法确认最新绑定状态，请稍后重新打开此页。'
      : accounts.length ? `已绑定 · ${accounts.map(account => account.name).join('、')}`
      : data ? '绑定音箱所属的小米账号，完成后即可在小米云播放页选择音箱。' : '正在读取绑定状态…'}</p>
    {accounts.length > 0 && (
      <ul className="sl-sources sl-accounts-list" data-testid="sl-account-list">
        {accounts.map(account => (
          <li key={account.id} data-testid={`sl-account-row-${account.id}`}>
            <span className="sl-account-name">{account.name}</span>
            <button
              type="button"
              id={`sl-logout-account-${account.id}`}
              data-testid={`sl-logout-account-${account.id}`}
              className="hg-btn hg-btn-sm hg-btn-danger-subtle"
              disabled={qrBusy || cancelling || modalOpen || logoutBusy}
              onClick={() => {
                setLogoutError('');
                setLogoutTarget({ id: account.id, name: account.name });
              }}
            >
              退出登录
            </button>
          </li>
        ))}
      </ul>
    )}
    {!modalOpen && progress && <p role="status">{progress}</p>}
    {readError && <p role="alert" className="hg-modal-danger-box">{readError}</p>}
    <div className="sl-row">
      <button ref={bindButtonRef} className="hg-btn" type="button" aria-disabled={qrBusy || cancelling || modalOpen || logoutBusy}
        id="sl-bind-account-btn" data-testid="sl-bind-account-btn" onClick={() => { if (!modalOpen && !logoutBusy) startLogin(); }}>
        {triggerLabel}
      </button>
    </div>
    <HyperGlassModal
      isOpen={Boolean(logoutTarget)}
      modalId="sl-logout-confirm"
      triggerElementId={logoutTarget ? `sl-logout-account-${logoutTarget.id}` : undefined}
      triggerRef={bindButtonRef}
      title="退出小米账号"
      closeDisabled={logoutBusy}
      onClose={() => {
        if (logoutBusy) return;
        setLogoutError('');
        setLogoutTarget(null);
      }}
      footer={
        <>
          <button
            type="button"
            className="hg-btn"
            disabled={logoutBusy}
            onClick={() => {
              setLogoutError('');
              setLogoutTarget(null);
            }}
          >
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-danger-solid"
            data-testid="sl-confirm-logout-btn"
            disabled={logoutBusy}
            onClick={() => void handleConfirmLogout()}
          >
            {logoutBusy ? '正在退出…' : '确认退出'}
          </button>
        </>
      }
    >
      <div className="hg-workbench-stack" style={{ gap: 12 }}>
        <p className="hg-modal-warn-box" style={{ margin: 0 }}>
          退出后将移除账号「{logoutTarget?.name || ''}」在 NAS 上保存的小米登录凭据及云端播放进度，该账号下的小爱音箱将不可用；本地曲库与歌单不受影响。
        </p>
        {logoutError ? (
          <p role="alert" className="hg-modal-danger-box" data-testid="sl-logout-error" style={{ margin: 0 }}>
            {logoutError}
          </p>
        ) : null}
      </div>
    </HyperGlassModal>
    <XiaomiAccountLoginModal
      isOpen={modalOpen}
      modalId="sl-login-modal"
      triggerElementId="sl-bind-account-btn"
      title="绑定小米账号"
      subtitle="凭据仅保存在 NAS 本地，不会上传第三方服务器。"
      dialogTestId="sl-login-dialog"
      errorTestId="sl-login-error"
      error={modalError}
      errorSequence={errorSequence}
      onClose={closeModal}
      cancelDisabled={false}
      tabs={XIAOMI_LOGIN_TABS}
      tab={tab}
      onTabChange={handleTabChange}
      actions={actions}
    >
      {tab === 'qr' ? (
        login ? (
          <SongloftLoginCode
            key={login.accountId}
            login={login}
            qrStatus={qrStatus}
            onInvalid={() => {
              const attempt = attemptRef.current;
              if (attempt) void stopWaiting(attempt, '二维码图片无法显示，请重新获取。', 'error');
            }}
          />
        ) : (
          <XiaomiLoginQrPanel
            image=""
            placeholder={qrView.placeholder}
            statusBadge={qrView.badge}
            statusMessage={qrView.hint}
          />
        )
      ) : null}

      {tab === 'redirect' ? (
        <XiaomiLoginRedirectPanel
          loginUrl={activeRedirectUrl}
          flowKey={login?.accountId || ''}
          statusBadge={qrStatus === 'scanned' ? '已扫码，待确认' : qrStatus === 'confirming' ? '正在获取授权' : '等待授权中'}
          completionVerb="绑定"
          testIdPrefix="sl"
          hostChannel={channel}
        />
      ) : null}

      {tab === 'password' ? (
        <XiaomiLoginPasswordPanel
          testIdPrefix="sl"
          busy={cred.busy}
          passwordHint="密码仅用于向小米官方接口计算哈希并换取音箱服务授权，NAS 不会保存明文密码。"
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
          completionVerb="绑定"
          onTwofaOptionBrowse={cred.handleTwofaOptionBrowse}
          onTwofaCodeChange={cred.setTwofaCode}
          onTwofaResend={(ch) => void cred.handleTwofaSelect(ch)}
        />
      ) : null}

      {tab === 'import' ? (
        <XiaomiLoginImportPanel
          testIdPrefix="sl"
          curlPlaceholder="在浏览器登录 account.xiaomi.com 或 i.mi.com 后，复制任意含 passToken Cookie 的请求的 cURL (bash/cmd/PowerShell) 粘贴到这里"
          manualHint="或手动填写 userId 与 passToken（换取音箱服务授权必须提供 passToken）："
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
  </div>;
}
