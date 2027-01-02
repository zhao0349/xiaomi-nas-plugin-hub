import { useEffect, useId, useRef, useState } from 'react';
import type { KeyboardEvent, ReactNode, Ref } from 'react';
import { HyperGlassTextarea } from './HyperGlassTextarea';
import { useToast } from './NotificationCenterProvider';
import { ScrollableRegion } from './ScrollableRegion';
import { SegmentedControl } from './SegmentedControl';
import type { FrontendHostChannel } from '../lib/navigation';
import {
  XIAOMI_AUTH_URL_RE,
  copyTextToClipboard,
  redirectActionLabel,
  selectElementText,
  twofaChannelShortLabel,
  type XiaomiLoginTab,
  type XiaomiTwofaChannel,
  type XiaomiTwofaChannelOption,
} from './xiaomiLoginHelpers';

export function XiaomiLoginStatusBadge({ label }: { label: string }) {
  return (
    <span className="xiaomi-login-status-pill" role="status">
      {label}
    </span>
  );
}

interface XiaomiLoginQrPanelProps {
  image: string;
  imageAlt?: string;
  onImageError?: () => void;
  fallback?: ReactNode;
  placeholder: string;
  statusBadge?: string;
  statusMessage: string;
  children?: ReactNode;
}

export function XiaomiLoginQrPanel({
  image, imageAlt = '小米账号登录二维码', onImageError, fallback, placeholder, statusBadge, statusMessage, children,
}: XiaomiLoginQrPanelProps) {
  return (
    <div className="xiaomi-login-qr">
      {image ? <img className="xiaomi-login-qr-img" src={image} alt={imageAlt} onError={onImageError} /> : (
        fallback ?? <p className="xiaomi-login-hint">{placeholder}</p>
      )}
      {statusBadge ? <XiaomiLoginStatusBadge label={statusBadge} /> : null}
      {statusMessage ? (
        <p className="xiaomi-login-hint xiaomi-login-qr-hint" role={statusBadge ? undefined : 'status'}>
          {statusMessage}
        </p>
      ) : null}
      {children}
    </div>
  );
}

export interface XiaomiLoginRedirectPanelProps {
  loginUrl: string;
  flowKey: string;
  statusBadge: string;
  completionVerb: '绑定' | '登录';
  testIdPrefix: string;
  hostChannel?: FrontendHostChannel;
}

export function XiaomiLoginRedirectPanel({
  loginUrl,
  flowKey,
  statusBadge,
  completionVerb,
  testIdPrefix,
  hostChannel = 'lan_browser',
}: XiaomiLoginRedirectPanelProps) {
  const toast = useToast();
  const validUrl = XIAOMI_AUTH_URL_RE.test(loginUrl) ? loginUrl : '';
  const mobile = hostChannel === 'mobile_app_webview';
  const desktop = hostChannel === 'desktop_micro_app';
  const defaultExpanded = desktop || mobile;
  const [detailsOpen, setDetailsOpen] = useState(defaultExpanded);
  const [copyState, setCopyState] = useState<'idle' | 'copied' | 'fallback'>('idle');
  const codeRef = useRef<HTMLElement>(null);
  const activeCopyKeyRef = useRef(`${flowKey}|${validUrl}`);
  activeCopyKeyRef.current = `${flowKey}|${validUrl}`;

  useEffect(() => {
    setCopyState('idle');
    setDetailsOpen(defaultExpanded);
  }, [validUrl, flowKey, defaultExpanded]);

  const handleCopy = async () => {
    if (!validUrl) return;
    const expectedKey = `${flowKey}|${validUrl}`;
    const copied = await copyTextToClipboard(validUrl, { focusAnchor: codeRef.current });
    if (activeCopyKeyRef.current !== expectedKey) return;
    if (copied) {
      setCopyState('copied');
    } else {
      setCopyState('fallback');
      selectElementText(codeRef.current);
      toast('无法访问剪贴板，请手动复制');
    }
  };

  return (
    <div className="xiaomi-login-stack xiaomi-login-redirect" data-testid={`${testIdPrefix}-redirect-panel`}>
      <p className="hg-modal-info-box xiaomi-login-info-box">
        {mobile ? (
          <>{validUrl ? '请点击「在新标签页打开」' : '请先点击下方「获取授权链接」，再手动打开链接'}，登录小米账号并确认授权。本页面会自动完成{completionVerb}。</>
        ) : desktop ? (
          <>点击下方按钮后，桌面端 APP 会在新标签页打开小米账号官方授权页。登录并确认授权后，本页面会自动完成{completionVerb}。</>
        ) : (
          <>点击下方按钮后，将弹出独立的小米账号官方授权窗口。请在窗口中登录并确认授权，完成后本页面会自动完成{completionVerb}。</>
        )}
      </p>
      {validUrl ? (
        <>
          <div className="xiaomi-login-redirect-status">
            <XiaomiLoginStatusBadge label={statusBadge || '等待授权中'} />
          </div>
          <details
            key={flowKey || validUrl}
            open={detailsOpen}
            onToggle={(e) => setDetailsOpen(e.currentTarget.open)}
            className="xiaomi-login-fallback-details"
            data-testid={`${testIdPrefix}-redirect-fallback`}
          >
            <summary className="xiaomi-login-fallback-summary">
              <span>{defaultExpanded ? '授权链接与打开方式' : '没有弹出窗口？点击查看解决方案'}</span>
              <span className="xiaomi-login-fallback-chevron" aria-hidden="true">▾</span>
            </summary>
            <div className="xiaomi-login-fallback-body">
              {desktop ? (
                <div
                  className="hg-modal-warn-box xiaomi-login-warn-box"
                  role="note"
                  data-testid={`${testIdPrefix}-redirect-channel-notice`}
                >
                  <p>
                    如果新标签页没有打开，请再次点击下方按钮，或复制授权链接到浏览器中打开。
                  </p>
                </div>
              ) : mobile ? (
                <div
                  className="hg-modal-warn-box xiaomi-login-warn-box"
                  role="note"
                  data-testid={`${testIdPrefix}-redirect-channel-notice`}
                >
                  <p>
                    检测到当前环境为手机端APP，请点击下方“在新标签页打开”按钮进行下一步。若多次尝试无效，请手动复制链接到浏览器中访问。
                  </p>
                  <p>
                    请注意，若成功跳转并授权，在最后一步“登录成功”界面，点击“确定”按钮后会跳转到小米账号管理页面。此时插件已授权成功且不再受影响，但系统返回键无法迅速返回插件页面。建议快速多次返回直到退回APP主页，或直接清除后台重进。
                  </p>
                </div>
              ) : (
                <p className="xiaomi-login-hint">
                  若无法弹出授权窗口，可尝试在新标签页中打开或手动复制链接后访问。
                </p>
              )}
              <div className="hg-modal-info-box xiaomi-login-url-box">
                <ScrollableRegion
                  as="code"
                  ref={codeRef}
                  label="授权链接"
                  className="xiaomi-login-url-code"
                  data-testid={`${testIdPrefix}-auth-link-code`}
                >
                  {validUrl}
                </ScrollableRegion>
              </div>
              <div className="xiaomi-login-fallback-actions">
                <a
                  className="hg-btn"
                  href={validUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  referrerPolicy="no-referrer"
                  data-testid={`${testIdPrefix}-open-auth-tab`}
                >
                  在新标签页打开
                </a>
                <button
                  type="button"
                  className="hg-btn"
                  onClick={() => void handleCopy()}
                  data-testid={`${testIdPrefix}-copy-auth-link`}
                >
                  {copyState === 'copied' ? '已复制' : '复制链接'}
                </button>
              </div>
              {copyState === 'fallback' ? (
                <p className="xiaomi-login-hint" role="status">无法访问剪贴板，请手动复制上方链接。</p>
              ) : null}
            </div>
          </details>
        </>
      ) : null}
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
  inputRef?: Ref<HTMLInputElement>;
}

export function XiaomiLoginCaptchaField({
  image, code, busy, refreshing, onRefresh, onCodeChange, onKeyDown, refreshTestId, inputTestId, inputRef,
}: XiaomiLoginCaptchaFieldProps) {
  const captchaInputId = useId();
  const refreshAriaLabel = image
    ? undefined
    : (refreshing ? '刷新中…正在获取图形验证码' : '点击重试获取图形验证码');
  return (
    <div className="xiaomi-login-field">
      <label htmlFor={captchaInputId} className="xiaomi-login-label">图形验证码</label>
      <div className="xiaomi-login-captcha-row">
        <button
          type="button"
          className="hg-btn xiaomi-login-captcha-refresh"
          onClick={onRefresh}
          disabled={busy}
          title="点击刷新验证码"
          aria-label={refreshAriaLabel}
          data-testid={refreshTestId}
        >
          {image ? <img className="xiaomi-login-captcha-img" src={image} alt="图形验证码图片，点击刷新" /> : (
            <span>{refreshing ? '刷新中…' : '点击重试'}</span>
          )}
        </button>
        <input
          ref={inputRef}
          id={captchaInputId}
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

export interface XiaomiLoginPasswordPanelProps {
  testIdPrefix: string;
  busy: boolean;
  passwordHint: string;
  accountInput: string;
  passwordInput: string;
  pwFlowId: string;
  captchaUrl: string;
  captchaCode: string;
  captchaRefreshing: boolean;
  onAccountChange: (value: string) => void;
  onPasswordChange: (value: string) => void;
  onCaptchaCodeChange: (value: string) => void;
  onCaptchaRefresh: () => void;
  onKeyDown: (event: KeyboardEvent<HTMLInputElement>) => void;
  twofaChannel: XiaomiTwofaChannel | null;
  twofaTarget: string;
  twofaDevices: ReadonlyArray<string>;
  twofaOptions: ReadonlyArray<XiaomiTwofaChannelOption>;
  twofaSent: boolean;
  twofaPushStatus: string;
  twofaCode: string;
  waitSec: number;
  completionVerb: '绑定' | '登录';
  onTwofaOptionBrowse: (option: XiaomiTwofaChannelOption) => void;
  onTwofaCodeChange: (value: string) => void;
  onTwofaResend: (channel: XiaomiTwofaChannel) => void;
  captchaInputRef?: Ref<HTMLInputElement>;
  twofaStackRef?: Ref<HTMLDivElement>;
  twofaInputRef?: Ref<HTMLInputElement>;
}

export function XiaomiLoginPasswordPanel({
  testIdPrefix,
  busy,
  passwordHint,
  accountInput,
  passwordInput,
  pwFlowId,
  captchaUrl,
  captchaCode,
  captchaRefreshing,
  onAccountChange,
  onPasswordChange,
  onCaptchaCodeChange,
  onCaptchaRefresh,
  onKeyDown,
  twofaChannel,
  twofaTarget,
  twofaDevices,
  twofaOptions,
  twofaSent,
  twofaPushStatus,
  twofaCode,
  waitSec,
  completionVerb,
  onTwofaOptionBrowse,
  onTwofaCodeChange,
  onTwofaResend,
  captchaInputRef,
  twofaStackRef,
  twofaInputRef,
}: XiaomiLoginPasswordPanelProps) {
  const twofaInputId = useId();

  if (twofaChannel) {
    return (
      <div ref={twofaStackRef} className="xiaomi-login-stack">
        {twofaOptions.length > 1 ? (
          <SegmentedControl
            options={twofaOptions.map((opt) => ({
              id: opt.channel,
              label: twofaChannelShortLabel(opt.channel),
            }))}
            value={twofaChannel}
            onChange={(next) => {
              if (busy || next === twofaChannel) return;
              const chosen = twofaOptions.find((opt) => opt.channel === next);
              if (!chosen) return;
              onTwofaOptionBrowse(chosen);
            }}
            ariaLabel="安全验证方式"
          />
        ) : null}
        {!twofaSent ? (
          <p className="hg-modal-info-box xiaomi-login-info-box">
            {twofaChannel === 'device_push'
              ? `点击下方「推送登录确认」后，将向您其他已登录的小米设备${twofaDevices.length > 0 ? `（${twofaDevices.join('、')}）` : ''}弹出登录确认请求。`
              : twofaChannel === 'device_code'
                ? `点击下方「发送验证码」后，将向您其他已登录的小米设备${twofaDevices.length > 0 ? `（${twofaDevices.join('、')}）` : ''}推送 6 位验证码。`
                : `点击下方「发送验证码」后，将向已绑定${twofaChannel === 'phone' ? '手机' : '邮箱'}（${twofaTarget || '已绑定目标'}）发送二次验证码。`}
          </p>
        ) : twofaChannel === 'device_push' ? (
          <>
            <p className="hg-modal-info-box xiaomi-login-info-box">
              该账号已开启安全验证，已向您其他已登录小米账号的设备
              {twofaDevices.length > 0 ? `（${twofaDevices.join('、')}）` : ''}
              发送登录确认弹窗，请在设备上点击「允许」。
            </p>
            <p className="xiaomi-login-hint" role="status">
              {twofaPushStatus === 'waiting' && `正在等待设备确认…确认后将继续${completionVerb}。`}
              {twofaPushStatus === 'expired' && '等待确认已超时或失效，请点击下方「重新推送」或切换其他验证方式。'}
              {twofaPushStatus === 'error' && '未能完成设备推送或确认，请点击下方「重新推送」或切换其他验证方式。'}
              {!twofaPushStatus && '如未收到弹窗，请点击下方「重新推送」或切换其他验证方式。'}
            </p>
          </>
        ) : (
          <>
            <p className="hg-modal-info-box xiaomi-login-info-box">
              {twofaChannel === 'device_code'
                ? `该账号已开启安全验证，已向您其他已登录的小米设备${twofaDevices.length > 0 ? `（${twofaDevices.join('、')}）` : ''}推送 6 位验证码。`
                : `该账号已开启安全验证，验证码已发送至${twofaChannel === 'phone' ? '手机' : '邮箱'}（${twofaTarget || '已绑定目标'}）。`}
            </p>
            <div className="xiaomi-login-field">
              <label htmlFor={twofaInputId} className="xiaomi-login-label">二次验证码</label>
              <div className="xiaomi-login-twofa-row">
                <input
                  ref={twofaInputRef}
                  id={twofaInputId}
                  type="text"
                  className="hg-input xiaomi-login-code-input xiaomi-login-grow"
                  value={twofaCode}
                  onChange={(e) => onTwofaCodeChange(e.target.value)}
                  onKeyDown={onKeyDown}
                  disabled={busy}
                  placeholder="请输入验证码"
                  autoComplete="one-time-code"
                  data-testid={`${testIdPrefix}-2fa-input`}
                />
                <button
                  type="button"
                  className="hg-btn"
                  onClick={() => onTwofaResend(twofaChannel)}
                  disabled={busy || waitSec > 0}
                  data-testid={`${testIdPrefix}-2fa-resend-btn`}
                >
                  {waitSec > 0 ? `${waitSec} 秒后可重发` : '重新发送'}
                </button>
              </div>
            </div>
          </>
        )}
      </div>
    );
  }

  return (
    <div className="xiaomi-login-stack">
      <label className="xiaomi-login-field">
        <span className="xiaomi-login-label">小米账号</span>
        <input
          type="text"
          className="hg-input"
          value={accountInput}
          onChange={(e) => onAccountChange(e.target.value)}
          onKeyDown={onKeyDown}
          disabled={busy}
          placeholder="手机号 / 邮箱 / 小米 ID"
          autoComplete="username"
          data-testid={`${testIdPrefix}-pw-account-input`}
        />
      </label>
      <label className="xiaomi-login-field">
        <span className="xiaomi-login-label">密码</span>
        <input
          type="password"
          className="hg-input"
          value={passwordInput}
          onChange={(e) => onPasswordChange(e.target.value)}
          onKeyDown={onKeyDown}
          disabled={busy}
          placeholder="输入小米账号密码"
          autoComplete="current-password"
          data-testid={`${testIdPrefix}-pw-password-input`}
        />
      </label>
      {pwFlowId ? (
        <XiaomiLoginCaptchaField
          image={captchaUrl}
          code={captchaCode}
          busy={busy}
          refreshing={captchaRefreshing}
          onRefresh={onCaptchaRefresh}
          onCodeChange={onCaptchaCodeChange}
          onKeyDown={onKeyDown}
          refreshTestId={`${testIdPrefix}-captcha-refresh-btn`}
          inputTestId={`${testIdPrefix}-captcha-input`}
          inputRef={captchaInputRef}
        />
      ) : null}
      <p className="xiaomi-login-hint">{passwordHint}</p>
    </div>
  );
}

export interface XiaomiLoginImportPanelProps {
  testIdPrefix: string;
  curlPlaceholder: string;
  manualHint: string;
  curlText: string;
  manualUid: string;
  manualPassToken: string;
  manualDeviceId: string;
  onCurlChange: (value: string) => void;
  onUidChange: (value: string) => void;
  onDeviceIdChange: (value: string) => void;
  onPassTokenChange: (value: string) => void;
}

export function XiaomiLoginImportPanel({
  testIdPrefix,
  curlPlaceholder,
  manualHint,
  curlText,
  manualUid,
  manualPassToken,
  manualDeviceId,
  onCurlChange,
  onUidChange,
  onDeviceIdChange,
  onPassTokenChange,
}: XiaomiLoginImportPanelProps) {
  return (
    <div className="xiaomi-login-stack">
      <label className="xiaomi-login-field">
        <span className="xiaomi-login-label">粘贴 DevTools cURL（可选，推荐）</span>
        <HyperGlassTextarea
          rows={4}
          variant="code"
          value={curlText}
          onChange={(e) => onCurlChange(e.target.value)}
          placeholder={curlPlaceholder}
          data-testid={`${testIdPrefix}-import-curl-input`}
        />
      </label>
      <p className="xiaomi-login-hint">{manualHint}</p>
      <div className="xiaomi-login-row">
        <label className="xiaomi-login-field xiaomi-login-grow">
          <span className="xiaomi-login-label">userId</span>
          <input
            type="text"
            className="hg-input"
            value={manualUid}
            onChange={(e) => onUidChange(e.target.value)}
            placeholder="数字 ID"
            data-testid={`${testIdPrefix}-import-uid-input`}
          />
        </label>
        <label className="xiaomi-login-field xiaomi-login-grow">
          <span className="xiaomi-login-label">deviceId（可选）</span>
          <input
            type="text"
            className="hg-input"
            value={manualDeviceId}
            onChange={(e) => onDeviceIdChange(e.target.value)}
            placeholder="留空自动生成"
            data-testid={`${testIdPrefix}-import-device-input`}
          />
        </label>
      </div>
      <label className="xiaomi-login-field">
        <span className="xiaomi-login-label">passToken</span>
        <input
          type="password"
          className="hg-input"
          value={manualPassToken}
          onChange={(e) => onPassTokenChange(e.target.value)}
          placeholder="粘贴 passToken"
          data-testid={`${testIdPrefix}-import-passtoken-input`}
        />
      </label>
    </div>
  );
}

export interface XiaomiLoginFooterActionsProps {
  tab: XiaomiLoginTab;
  hostChannel: FrontendHostChannel;
  redirectReady: boolean;
  testIdPrefix: string;
  qrBusy: boolean;
  redirectBusy: boolean;
  credBusy: boolean;
  captchaRefreshing: boolean;
  twofaChannel: XiaomiTwofaChannel | null;
  twofaSent: boolean;
  waitSec: number;
  passwordSubmitDisabled: boolean;
  twofaSubmitDisabled: boolean;
  importSubmitDisabled: boolean;
  importLabel: string;
  importBusyLabel: string;
  onQrRefresh: () => void;
  onRedirectOpen: () => void;
  onTwofaSelect: (channel: XiaomiTwofaChannel) => void;
  onTwofaVerify: () => void;
  onPasswordSubmit: () => void;
  onImportSubmit: () => void;
  twofaSendBtnRef?: Ref<HTMLButtonElement>;
  twofaResendBtnRef?: Ref<HTMLButtonElement>;
}

export function XiaomiLoginFooterPrimaryActions({
  tab,
  hostChannel,
  redirectReady,
  testIdPrefix,
  qrBusy,
  redirectBusy,
  credBusy,
  captchaRefreshing,
  twofaChannel,
  twofaSent,
  waitSec,
  passwordSubmitDisabled,
  twofaSubmitDisabled,
  importSubmitDisabled,
  importLabel,
  importBusyLabel,
  onQrRefresh,
  onRedirectOpen,
  onTwofaSelect,
  onTwofaVerify,
  onPasswordSubmit,
  onImportSubmit,
  twofaSendBtnRef,
  twofaResendBtnRef,
}: XiaomiLoginFooterActionsProps) {
  if (tab === 'qr') {
    return (
      <button
        type="button"
        className="hg-btn hg-btn-primary"
        onClick={onQrRefresh}
        disabled={qrBusy}
        data-testid={`${testIdPrefix}-qr-refresh-btn`}
      >
        刷新二维码
      </button>
    );
  }
  if (tab === 'redirect') {
    return (
      <button
        type="button"
        className="hg-btn hg-btn-primary"
        onClick={onRedirectOpen}
        disabled={redirectBusy}
        data-testid={`${testIdPrefix}-open-auth-link`}
      >
        {redirectBusy ? '正在获取授权链接…' : redirectActionLabel(hostChannel, redirectReady)}
      </button>
    );
  }
  if (tab === 'password') {
    if (twofaChannel && !twofaSent) {
      return (
        <button
          ref={twofaSendBtnRef}
          type="button"
          className="hg-btn hg-btn-primary"
          onClick={() => onTwofaSelect(twofaChannel)}
          disabled={credBusy}
          data-testid={`${testIdPrefix}-2fa-send-btn`}
        >
          {twofaChannel === 'device_push'
            ? (credBusy ? '推送中…' : '推送登录确认')
            : (credBusy ? '发送中…' : '发送验证码')}
        </button>
      );
    }
    if (twofaChannel === 'device_push') {
      return (
        <button
          ref={twofaResendBtnRef}
          type="button"
          className="hg-btn hg-btn-primary"
          onClick={() => onTwofaSelect('device_push')}
          disabled={credBusy || waitSec > 0}
          data-testid={`${testIdPrefix}-2fa-resend-btn`}
        >
          {waitSec > 0 ? `${waitSec} 秒后可重推` : credBusy ? '推送中…' : '重新推送'}
        </button>
      );
    }
    if (twofaChannel) {
      return (
        <button
          type="button"
          className="hg-btn hg-btn-primary"
          onClick={onTwofaVerify}
          disabled={twofaSubmitDisabled}
          data-testid={`${testIdPrefix}-2fa-submit-btn`}
        >
          {credBusy ? '验证中…' : '提交验证码'}
        </button>
      );
    }
    return (
      <button
        type="button"
        className="hg-btn hg-btn-primary"
        onClick={onPasswordSubmit}
        disabled={passwordSubmitDisabled}
        data-testid={`${testIdPrefix}-pw-submit-btn`}
      >
        {captchaRefreshing ? '刷新中…' : credBusy ? '登录中…' : '登录'}
      </button>
    );
  }
  return (
    <button
      type="button"
      className="hg-btn hg-btn-primary"
      onClick={onImportSubmit}
      disabled={importSubmitDisabled}
      data-testid={`${testIdPrefix}-import-submit-btn`}
    >
      {credBusy ? importBusyLabel : importLabel}
    </button>
  );
}
