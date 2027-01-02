import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  acceptLoginEnter,
  closeReservedXiaomiAuthPopup,
  copyTextToClipboard,
  navigateReservedXiaomiAuthPopup,
  openXiaomiAuthTab,
  reserveXiaomiAuthPopup,
  selectElementText,
  XIAOMI_LOGIN_TABS,
  XiaomiAccountLoginModal,
  XiaomiLoginCaptchaField,
  XiaomiLoginImportPanel,
  XiaomiLoginPasswordPanel,
  XiaomiLoginQrPanel,
  XiaomiLoginRedirectPanel,
} from '../components/XiaomiAccountLoginModal.tsx';
import {
  AccountLoginModal,
  activeQrImage,
  LoginRequestGate,
  passwordAttemptRecovery,
  pollQrLoginStatus,
  pollTwofaPushStatus,
  preserveTwofaCodeAfterSelect,
  startLoginStatusPolling,
  twofaChannelShortLabel,
  twofaResendDeadline,
} from '../workbenches/micloudbackup/AccountModals.tsx';
import { MiCloudApiError } from '../workbenches/micloudbackup/client.ts';
import { classifyRunStatusBucket, runStatusMeta } from '../workbenches/micloudbackup/types.ts';
import { SongloftApiError } from '../workbenches/songloft/client.ts';
import {
  isXiaomiLoginApiError,
  LoginRequestGate as SharedLoginRequestGate,
  passwordAttemptRecovery as sharedPasswordAttemptRecovery,
  pollTwofaPushStatus as sharedPollTwofaPushStatus,
  startSerialPolling,
} from './xiaomiLoginFlow.ts';

test('Xiaomi login presentation preserves the real MiCloud modal and supports caller-owned panels', () => {
  const noop = () => {};
  const mc = renderToStaticMarkup(React.createElement(AccountLoginModal, {
    isOpen: true, reloginAccount: null, onClose: noop, onSuccess: noop,
  }));
  assert.match(mc, /data-testid="mcb-login-dialog"/);
  assert.match(mc, /role="tablist" aria-label="登录方式"/);
  assert.match(mc, /扫码登录/);
  assert.match(mc, /账号密码/);
  assert.match(mc, /导入登录凭据/);
  assert.match(mc, /跳转登录/);
  assert.match(mc, /data-testid="mcb-qr-refresh-btn"/);
  assert.match(mc, /暂未获取到二维码/);

  const common = renderToStaticMarkup(React.createElement(XiaomiAccountLoginModal, {
    isOpen: true, modalId: 'example-login', title: '示例授权',
    error: '操作暂时失败', errorSequence: 1, errorTestId: 'example-error',
    onClose: noop, cancelDisabled: true,
    tabs: [{ id: 'qr', label: '扫码' }], tab: 'qr', onTabChange: noop,
    actions: React.createElement('button', { type: 'button' }, '重试'),
    children: React.createElement(XiaomiLoginQrPanel, {
      image: 'data:image/png;base64,AA==', placeholder: '加载中',
      statusBadge: '等待授权中',
      statusMessage: '示例操作说明', children: React.createElement('p', null, '示例操作'),
    }),
  }));
  assert.match(common, /role="alert"[^>]*data-testid="example-error"/);
  assert.match(common, /操作暂时失败/);
  assert.match(common, /disabled="">取消<\/button>/);
  assert.match(common, /alt="小米账号登录二维码"/);
  assert.match(common, /class="xiaomi-login-status-pill" role="status">等待授权中<\/span>/);
  assert.match(common, /示例操作/);
  assert.doesNotMatch(common, /role="tablist"|加载中|账号密码|导入登录凭据/);

  // Redirect panel: idle hides waiting badge, fallback details, and link; active shows collapsed details.
  const idleRedirect = renderToStaticMarkup(React.createElement(XiaomiLoginRedirectPanel, {
    loginUrl: '', flowKey: '', statusBadge: '等待授权中', completionVerb: '绑定', testIdPrefix: 'demo',
  }));
  assert.match(idleRedirect, /本页面会自动完成绑定/);
  assert.doesNotMatch(idleRedirect, /等待授权中|没有弹出窗口|<details|demo-auth-link-code|demo-copy-auth-link|demo-open-auth-tab/);

  const activeRedirect = renderToStaticMarkup(React.createElement(XiaomiLoginRedirectPanel, {
    loginUrl: 'https://account.xiaomi.com/pass/serviceLogin?sid=mijia',
    flowKey: 'flow-1',
    statusBadge: '等待授权中',
    completionVerb: '登录',
    testIdPrefix: 'demo',
  }));
  assert.match(activeRedirect, /class="xiaomi-login-status-pill" role="status">等待授权中<\/span>/);
  assert.match(activeRedirect, /<details[^>]*data-testid="demo-redirect-fallback">/);
  assert.doesNotMatch(activeRedirect, /<details[^>]*open=/);
  assert.doesNotMatch(activeRedirect, /demo-redirect-channel-notice/);
  assert.match(activeRedirect, /没有弹出窗口？点击查看解决方案/);
  assert.match(activeRedirect, /若无法弹出授权窗口，可尝试在新标签页中打开或手动复制链接后访问。/);
  assert.match(activeRedirect, /data-testid="demo-auth-link-code"[^>]*>https:\/\/account\.xiaomi\.com\/pass\/serviceLogin\?sid=mijia<\/code>/);
  assert.match(activeRedirect, /data-testid="demo-open-auth-tab"[^>]*>在新标签页打开<\/a>/);
  assert.match(activeRedirect, /data-testid="demo-copy-auth-link"[^>]*>复制链接<\/button>/);

  // Desktop APP auto-expands fallback details and renders yellow desktop warning box.
  const desktopRedirect = renderToStaticMarkup(React.createElement(XiaomiLoginRedirectPanel, {
    loginUrl: 'https://account.xiaomi.com/pass/serviceLogin?sid=mijia',
    flowKey: 'flow-d',
    statusBadge: '等待授权中',
    completionVerb: '登录',
    testIdPrefix: 'demo',
    hostChannel: 'desktop_micro_app',
  }));
  assert.match(desktopRedirect, /<details[^>]*open=""[^>]*data-testid="demo-redirect-fallback"/);
  assert.match(desktopRedirect, /class="hg-modal-warn-box xiaomi-login-warn-box" role="note" data-testid="demo-redirect-channel-notice"/);
  assert.match(desktopRedirect, /在新标签页打开小米账号官方授权页/);
  assert.match(desktopRedirect, /如果新标签页没有打开/);
  assert.doesNotMatch(desktopRedirect, /独立窗口|弹出窗口|授权窗口/);

  // Mobile APP auto-expands fallback details and renders two-paragraph yellow guidance box.
  const mobileRedirect = renderToStaticMarkup(React.createElement(XiaomiLoginRedirectPanel, {
    loginUrl: 'https://account.xiaomi.com/pass/serviceLogin?sid=mijia',
    flowKey: 'flow-m',
    statusBadge: '等待授权中',
    completionVerb: '绑定',
    testIdPrefix: 'demo',
    hostChannel: 'mobile_app_webview',
  }));
  assert.match(mobileRedirect, /<details[^>]*open=""[^>]*data-testid="demo-redirect-fallback"/);
  assert.match(mobileRedirect, /class="hg-modal-warn-box xiaomi-login-warn-box" role="note" data-testid="demo-redirect-channel-notice"/);
  assert.match(mobileRedirect, /检测到当前环境为手机端APP，请点击下方“在新标签页打开”按钮进行下一步。若多次尝试无效，请手动复制链接到浏览器中访问。/);
  assert.match(mobileRedirect, /请注意，若成功跳转并授权，在最后一步“登录成功”界面，点击“确定”按钮后会跳转到小米账号管理页面。/);

  // Tab order places 跳转登录 as the 3rd option.
  assert.deepEqual(XIAOMI_LOGIN_TABS.map(t => t.id), ['qr', 'password', 'redirect', 'import']);

  // Reserved popup severs opener before navigating and closes cleanly on failure.
  let closed = false;
  let replacedWith = '';
  const fakePopup: { opener?: unknown; closed: boolean; location: { replace: (u: string) => void }; close: () => void } = {
    opener: { parent: true },
    closed: false,
    location: { replace: (u: string) => { replacedWith = u; } },
    close: () => { closed = true; fakePopup.closed = true; },
  };
  const reserved = reserveXiaomiAuthPopup({
    screenX: 100, screenY: 50, outerWidth: 1200, outerHeight: 800,
    open: () => fakePopup,
  });
  assert.ok(reserved);
  assert.equal(navigateReservedXiaomiAuthPopup(reserved, 'https://evil.example/'), false);
  assert.equal(replacedWith, '');
  assert.equal(navigateReservedXiaomiAuthPopup(reserved, 'https://account.xiaomi.com/pass/serviceLogin?sid=mijia'), true);
  assert.equal(fakePopup.opener, null);
  assert.equal(replacedWith, 'https://account.xiaomi.com/pass/serviceLogin?sid=mijia');
  closeReservedXiaomiAuthPopup(reserved);
  assert.equal(closed, true);

  // Browser popups with a document must navigate via no-referrer meta + anchor
  // click instead of location.replace so the opener Referer never leaks.
  const headNodes: Array<Record<string, unknown>> = [];
  const bodyNodes: Array<Record<string, unknown>> = [];
  let docPopupReplaced = '';
  let anchorClicks = 0;
  const browserPopup = {
    opener: {} as unknown,
    closed: false,
    document: {
      head: { appendChild: (node: unknown) => { headNodes.push(node as Record<string, unknown>); } },
      body: { appendChild: (node: unknown) => { bodyNodes.push(node as Record<string, unknown>); } },
      createElement: (tag: string) => {
        const el: Record<string, unknown> = { tag };
        if (tag === 'a') {
          el.click = () => { anchorClicks += 1; };
        }
        return el;
      },
    },
    location: { replace: (url: string) => { docPopupReplaced = url; } },
    close: () => { browserPopup.closed = true; },
  };
  assert.equal(navigateReservedXiaomiAuthPopup(browserPopup, 'https://evil.example/'), false);
  assert.equal(headNodes.length, 0);
  assert.equal(bodyNodes.length, 0);
  assert.equal(docPopupReplaced, '');
  assert.equal(
    navigateReservedXiaomiAuthPopup(browserPopup, 'https://ak.account.xiaomi.com/longPolling/login?ticket=lp_test'),
    true,
  );
  assert.equal(browserPopup.opener, null);
  assert.equal(docPopupReplaced, '');
  assert.equal(anchorClicks, 1);
  assert.deepEqual(headNodes, [{ tag: 'meta', name: 'referrer', content: 'no-referrer' }]);
  assert.equal(bodyNodes.length, 1);
  assert.equal(bodyNodes[0].tag, 'a');
  assert.equal(bodyNodes[0].href, 'https://ak.account.xiaomi.com/longPolling/login?ticket=lp_test');
  assert.equal(bodyNodes[0].rel, 'noreferrer');
  assert.equal(bodyNodes[0].referrerPolicy, 'no-referrer');

  // Shared password & import panels render caller prefixes consistently.
  const pwHtml = renderToStaticMarkup(React.createElement(XiaomiLoginPasswordPanel, {
    testIdPrefix: 'demo', busy: false, passwordHint: '提示', accountInput: '', passwordInput: '',
    pwFlowId: '', captchaUrl: '', captchaCode: '', captchaRefreshing: false,
    onAccountChange: noop, onPasswordChange: noop, onCaptchaCodeChange: noop,
    onCaptchaRefresh: noop, onKeyDown: noop,
    twofaChannel: null, twofaTarget: '', twofaDevices: [], twofaOptions: [],
    twofaSent: false, twofaPushStatus: '', twofaCode: '', waitSec: 0, completionVerb: '登录',
    onTwofaOptionBrowse: noop, onTwofaCodeChange: noop, onTwofaResend: noop,
  }));
  assert.match(pwHtml, /data-testid="demo-pw-account-input"/);
  const impHtml = renderToStaticMarkup(React.createElement(XiaomiLoginImportPanel, {
    testIdPrefix: 'demo', curlPlaceholder: 'curl', manualHint: 'hint',
    curlText: '', manualUid: '', manualPassToken: '', manualDeviceId: '',
    onCurlChange: noop, onUidChange: noop, onDeviceIdChange: noop, onPassTokenChange: noop,
  }));
  assert.match(impHtml, /data-testid="demo-import-curl-input"/);
  assert.equal(XIAOMI_LOGIN_TABS.length, 4);
});

test('openXiaomiAuthTab, copyTextToClipboard, and selectElementText handle restricted hosts safely', async () => {
  // openXiaomiAuthTab: valid URL appends, clicks, removes via removeChild; invalid URL is rejected.
  const appended: Array<Record<string, unknown>> = [];
  const removed: Array<Record<string, unknown>> = [];
  let tabClicks = 0;
  const fakeAnchorDoc = {
    body: {
      appendChild: (node: unknown) => { appended.push(node as Record<string, unknown>); },
      removeChild: (node: unknown) => { removed.push(node as Record<string, unknown>); },
    },
    createElement: (tag: string) => {
      const el: Record<string, unknown> = { tag, style: {} };
      if (tag === 'a') {
        el.click = () => { tabClicks += 1; };
      }
      return el;
    },
  };
  assert.equal(openXiaomiAuthTab('https://evil.example/auth', fakeAnchorDoc), false);
  assert.equal(appended.length, 0);
  assert.equal(openXiaomiAuthTab('https://ak.account.xiaomi.com/longPolling/login?ticket=lp_1', fakeAnchorDoc), true);
  assert.equal(tabClicks, 1);
  assert.equal(appended.length, 1);
  assert.equal(removed.length, 1);
  assert.equal(appended[0].target, '_blank');
  assert.equal(appended[0].rel, 'noopener noreferrer');
  assert.equal(appended[0].referrerPolicy, 'no-referrer');

  // copyTextToClipboard: Async Clipboard success short-circuits fallback.
  let asyncCopied = '';
  assert.equal(await copyTextToClipboard('https://account.xiaomi.com/a', {
    navigator: { clipboard: { writeText: async (v) => { asyncCopied = v; } } },
  }), true);
  assert.equal(asyncCopied, 'https://account.xiaomi.com/a');

  // By default the fallback restores focus only on success.
  let restoredCalls = 0;
  const makeCopyDoc = (execOk: boolean) => {
    const bodyNodes: unknown[] = [];
    const removedNodes: unknown[] = [];
    let selectedRange: [number, number] | null = null;
    const doc = {
      activeElement: { isConnected: true, focus: () => { restoredCalls += 1; } },
      body: {
        appendChild: (node: unknown) => { bodyNodes.push(node); },
        removeChild: (node: unknown) => { removedNodes.push(node); },
      },
      createElement: () => ({
        value: '',
        style: {},
        setAttribute: () => {},
        select: () => {},
        setSelectionRange: (s: number, e: number) => { selectedRange = [s, e]; },
      }),
      execCommand: (cmd: string) => cmd === 'copy' && execOk,
    };
    return { doc, bodyNodes, removedNodes, getRange: () => selectedRange };
  };
  const okFb = makeCopyDoc(true);
  assert.equal(await copyTextToClipboard('hello', {
    navigator: { clipboard: { writeText: async () => { throw new Error('denied'); } } },
    document: okFb.doc,
  }), true);
  assert.equal(okFb.bodyNodes.length, 1);
  assert.equal(okFb.removedNodes.length, 1);
  assert.deepEqual(okFb.getRange(), [0, 5]);
  assert.equal(restoredCalls, 1);

  const failFb = makeCopyDoc(false);
  assert.equal(await copyTextToClipboard('hello', {
    navigator: { clipboard: { writeText: async () => { throw new Error('denied'); } } },
    document: failFb.doc,
  }), false);
  assert.equal(failFb.removedNodes.length, 1);
  assert.equal(restoredCalls, 1, 'failed copy must not steal focus before caller selects URL');

  // selectElementText: prefers ShadowRoot.getSelection() and falls back to setBaseAndExtent.
  let selectedContents: unknown = null;
  let extentArgs: unknown[] | null = null;
  let shadowSelUsed = false;
  let windowSelUsed = false;
  const shadowNode = {
    childNodes: { length: 1 },
    ownerDocument: { createRange: () => ({ selectNodeContents: (n: unknown) => { selectedContents = n; } }) },
    getRootNode: () => ({
      getSelection: () => {
        shadowSelUsed = true;
        return {
          removeAllRanges: () => {},
          addRange: () => {},
          toString: () => '',
          setBaseAndExtent: (...args: unknown[]) => { extentArgs = args; },
        };
      },
    }),
  };
  assert.equal(selectElementText(shadowNode, {
    window: { getSelection: () => { windowSelUsed = true; return null; } },
  }), true);
  assert.equal(shadowSelUsed, true);
  assert.equal(windowSelUsed, false);
  assert.equal(selectedContents, shadowNode);
  assert.deepEqual(extentArgs, [shadowNode, 0, shadowNode, 1]);
});

test('Xiaomi login CAPTCHA fallback is accessible and Enter respects IME and repetition', () => {
  const noop = () => {};
  const captcha = renderToStaticMarkup(React.createElement(XiaomiLoginCaptchaField, {
    image: '', code: '', busy: false, refreshing: false,
    onRefresh: noop, onCodeChange: noop, onKeyDown: noop,
  }));
  assert.match(captcha, /aria-label="点击重试获取图形验证码"[^>]*>/);
  assert.match(captcha, /aria-label="图形验证码"[^>]*disabled=""/);
  const key = (extra: Record<string, unknown> = {}) => {
    let prevented = false;
    const accepted = acceptLoginEnter({
      key: 'Enter', defaultPrevented: false,
      nativeEvent: { isComposing: false, keyCode: 13 },
      preventDefault: () => { prevented = true; }, ...extra,
    } as React.KeyboardEvent<HTMLInputElement>);
    return { accepted, prevented };
  };
  assert.deepEqual(key(), { accepted: true, prevented: true });
  assert.deepEqual(key({ repeat: true }), { accepted: false, prevented: true });
  assert.deepEqual(key({ nativeEvent: { isComposing: true, keyCode: 13 } }), { accepted: false, prevented: false });
  assert.deepEqual(key({ nativeEvent: { isComposing: false, keyCode: 229 } }), { accepted: false, prevented: false });
});

test('XiaomiLoginPasswordPanel 2FA label and CAPTCHA accessible names satisfy WCAG labeling rules for both plugins', () => {
  const noop = () => {};
  const escapeRegExp = (value: string) => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const basePasswordPanelProps = {
    busy: false,
    passwordHint: '密码仅用于向小米官方发起登录。',
    accountInput: '',
    passwordInput: '',
    pwFlowId: '',
    captchaUrl: '',
    captchaCode: '',
    captchaRefreshing: false,
    onAccountChange: noop,
    onPasswordChange: noop,
    onCaptchaCodeChange: noop,
    onCaptchaRefresh: noop,
    onKeyDown: noop,
    twofaChannel: null as 'phone' | null,
    twofaTarget: '138****0000',
    twofaDevices: [] as string[],
    twofaOptions: [] as Array<{ channel: 'phone'; label: string }>,
    twofaSent: false,
    twofaPushStatus: '',
    twofaCode: '',
    waitSec: 0,
    completionVerb: '登录' as const,
    onTwofaOptionBrowse: noop,
    onTwofaCodeChange: noop,
    onTwofaResend: noop,
  };

  for (const testIdPrefix of ['mcb', 'sl'] as const) {
    const twofaReady = renderToStaticMarkup(React.createElement(XiaomiLoginPasswordPanel, {
      ...basePasswordPanelProps,
      testIdPrefix,
      twofaChannel: 'phone',
      twofaSent: true,
      waitSec: 0,
    }));
    assert.match(twofaReady, /<div class="xiaomi-login-field"><label for="([^"]+)" class="xiaomi-login-label">二次验证码<\/label>/);
    assert.doesNotMatch(twofaReady, /<label class="xiaomi-login-field">[\s\S]*二次验证码/);
    const twofaLabelMatch = twofaReady.match(/<label for="([^"]+)" class="xiaomi-login-label">二次验证码<\/label>/);
    assert.ok(twofaLabelMatch, `${testIdPrefix}: 2FA field should render an explicit label for 二次验证码`);
    const twofaId = twofaLabelMatch[1];
    assert.match(twofaReady, new RegExp(`<input[^>]*\\bid="${escapeRegExp(twofaId)}"[^>]*data-testid="${testIdPrefix}-2fa-input"`));
    assert.match(twofaReady, new RegExp(`</label><div class="xiaomi-login-twofa-row">[\\s\\S]*data-testid="${testIdPrefix}-2fa-resend-btn"[^>]*>重新发送</button>`));

    const twofaCountdown = renderToStaticMarkup(React.createElement(XiaomiLoginPasswordPanel, {
      ...basePasswordPanelProps,
      testIdPrefix,
      twofaChannel: 'phone',
      twofaSent: true,
      twofaCode: '123456',
      waitSec: 42,
    }));
    assert.match(twofaCountdown, new RegExp(`</label><div class="xiaomi-login-twofa-row">[\\s\\S]*data-testid="${testIdPrefix}-2fa-resend-btn"[^>]*>42 秒后可重发</button>`));

    const loadedCaptcha = renderToStaticMarkup(React.createElement(XiaomiLoginPasswordPanel, {
      ...basePasswordPanelProps,
      testIdPrefix,
      pwFlowId: 'flow-captcha',
      captchaUrl: 'data:image/png;base64,AA==',
    }));
    const captchaLabelMatch = loadedCaptcha.match(/<label for="([^"]+)" class="xiaomi-login-label">图形验证码<\/label>/);
    assert.ok(captchaLabelMatch, `${testIdPrefix}: CAPTCHA field should render an explicit label for 图形验证码`);
    const captchaId = captchaLabelMatch[1];
    assert.match(loadedCaptcha, new RegExp(`<input[^>]*\\bid="${escapeRegExp(captchaId)}"[^>]*data-testid="${testIdPrefix}-captcha-input"`));
    const loadedBtnMatch = loadedCaptcha.match(new RegExp(`<button[^>]*data-testid="${testIdPrefix}-captcha-refresh-btn"[^>]*>`));
    assert.ok(loadedBtnMatch, `${testIdPrefix}: CAPTCHA refresh button should render`);
    assert.doesNotMatch(loadedBtnMatch[0], /\baria-label=/, `${testIdPrefix}: loaded CAPTCHA button should not override image alt text with aria-label`);
    assert.match(loadedCaptcha, /<img class="xiaomi-login-captcha-img"[^>]*alt="图形验证码图片，点击刷新"/);

    const refreshingCaptcha = renderToStaticMarkup(React.createElement(XiaomiLoginPasswordPanel, {
      ...basePasswordPanelProps,
      testIdPrefix,
      busy: true,
      pwFlowId: 'flow-captcha',
      captchaUrl: '',
      captchaRefreshing: true,
    }));
    assert.match(refreshingCaptcha, new RegExp(`aria-label="刷新中…正在获取图形验证码"[^>]*data-testid="${testIdPrefix}-captcha-refresh-btn"[^>]*><span>刷新中…</span></button>`));
    assert.match(refreshingCaptcha, /role="status">正在获取新的图形验证码…<\/p>/);

    const retryCaptcha = renderToStaticMarkup(React.createElement(XiaomiLoginPasswordPanel, {
      ...basePasswordPanelProps,
      testIdPrefix,
      pwFlowId: 'flow-captcha',
      captchaUrl: '',
      captchaRefreshing: false,
    }));
    assert.match(retryCaptcha, new RegExp(`aria-label="点击重试获取图形验证码"[^>]*data-testid="${testIdPrefix}-captcha-refresh-btn"[^>]*><span>点击重试</span></button>`));
  }
});

test('MiCloud login requests reject duplicates and ignore responses from a cancelled opening', () => {
  const gate = new LoginRequestGate();
  const first = gate.begin();
  assert.ok(first);
  assert.equal(gate.begin(), null);
  assert.equal(gate.isCurrent(first), true);
  // Changing the login method, closing the dialog or discarding a flow aborts
  // the pending request; a late result/finally must not affect the new one.
  gate.cancel();
  assert.equal(first.signal.aborted, true);
  const second = gate.begin();
  assert.ok(second);
  assert.equal(gate.isCurrent(first), false);
  assert.equal(gate.finish(first), false);
  assert.equal(gate.begin(), null);
  assert.equal(gate.isCurrent(second), true);
  assert.equal(gate.finish(second), true);
  assert.equal(gate.isCurrent(second), false);
  assert.ok(gate.begin());
  gate.cancel();
});


test('MiCloud QR images are only scannable while polling a live flow', async () => {
  for (const status of ['waiting', 'scanned']) assert.equal(activeQrImage(status, 'old QR'), 'old QR');
  for (const status of ['', 'loading', 'error', 'expired', 'cancelled', 'completed']) {
    assert.equal(activeQrImage(status, 'old QR'), '');
  }
  const missing = await pollQrLoginStatus('gone', async () => {
    throw new MiCloudApiError('会话不存在', 'QR_FLOW_NOT_FOUND', 404);
  });
  assert.equal(missing?.status, 'expired');
  assert.equal(missing?.flowId, 'gone');
  assert.equal(missing?.error, null, 'the active login tab supplies the retry instruction');
  assert.equal(await pollQrLoginStatus('live', async () => {
    throw new MiCloudApiError('网络中断', 'NETWORK_ERROR', 0);
  }), null);
});

test('MiCloud submitted password challenge resets on definitive failure, not retryable errors', () => {
  for (const stage of ['captcha', 'twofa'] as const) {
    for (const [code, status] of [
      ['LOGIN_FAILED', 401], ['LOGIN_FLOW_NOT_FOUND', 404], ['LOGIN_2FA_SEND_FAILED', 502], ['NETWORK_ERROR', 502],
    ] as const) {
      assert.equal(passwordAttemptRecovery(new MiCloudApiError('保留这个错误原因', code, status), stage), 'restart');
    }
    for (const [code, status] of [
      ['LOGIN_FLOW_BUSY', 409], ['LOGIN_INVALID_CODE', 400], ['LOGIN_2FA_WRONG', 400],
    ] as const) {
      assert.equal(passwordAttemptRecovery(new MiCloudApiError('可重试', code, status), stage), 'keep');
    }
  }
});

test('MiCloud login transport failure cannot reuse a possibly consumed CAPTCHA or two-factor ticket', () => {
  for (const [code, status] of [['NETWORK_ERROR', 0], ['TIMEOUT', 0], [null, 502]] as const) {
    const error = new MiCloudApiError('结果未知', code, status);
    assert.equal(passwordAttemptRecovery(error, 'captcha'), 'refresh');
    assert.equal(passwordAttemptRecovery(error, 'twofa'), 'check-account');
  }
});

test('MiCloud history displays recovered interrupted runs clearly', () => {
  assert.deepEqual(runStatusMeta('interrupted'), { label: '运行中断', tone: 'warning' });
  assert.equal(classifyRunStatusBucket({ status: 'interrupted', failedCount: 0 }), 'error');
});

test('MiCloud two-factor push polling and short channel labels handle expiry and transient errors', async () => {
  assert.equal(twofaChannelShortLabel('device_push'), '小米设备');
  assert.equal(twofaChannelShortLabel('device_code'), '小米设备');
  assert.equal(twofaChannelShortLabel('phone'), '手机短信');
  assert.equal(twofaChannelShortLabel('email'), '邮箱');

  const waiting = await pollTwofaPushStatus('flow-1', async () => ({
    flowId: 'flow-1',
    channel: 'device_push',
    status: 'waiting',
    error: null,
    account: null,
  }) as never);
  assert.equal(waiting?.status, 'waiting');

  const expired = await pollTwofaPushStatus('flow-2', async () => {
    throw new MiCloudApiError('expired', 'LOGIN_FLOW_NOT_FOUND', 404);
  });
  assert.equal(expired?.status, 'expired');
  assert.equal(expired?.terminal, true);

  const transient = await pollTwofaPushStatus('flow-3', async () => {
    throw new MiCloudApiError('network', 'NETWORK_ERROR', 0);
  });
  assert.equal(transient, null);
});

test('MiCloud QR and push status requests forward their cancellation signal', async () => {
  const controller = new AbortController();
  const signals: (AbortSignal | undefined)[] = [];
  for (const poll of [pollQrLoginStatus, pollTwofaPushStatus]) {
    await poll('fixture', async (_path, signal) => {
      signals.push(signal);
      throw new MiCloudApiError('network', 'NETWORK_ERROR', 0);
    }, controller.signal);
  }
  assert.deepEqual(signals, [controller.signal, controller.signal]);
});

test('MiCloud login polling is serial and ignores a response that arrives after cancellation', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let resolve: (status: string | null) => void = () => {};
  const signals: AbortSignal[] = [];
  const statuses: string[] = [];
  const cancel = startLoginStatusPolling<string>(
    (signal) => {
      signals.push(signal);
      return new Promise((done) => { resolve = done; });
    },
    (status) => statuses.push(status),
  );
  try {
    t.mock.timers.tick(2000);
    assert.equal(signals.length, 1);
    t.mock.timers.tick(6000);
    assert.equal(signals.length, 1, 'no overlapping status requests while the first is pending');
    resolve('waiting');
    await Promise.resolve();
    assert.deepEqual(statuses, ['waiting']);
    t.mock.timers.tick(1999);
    assert.equal(signals.length, 1);
    t.mock.timers.tick(1);
    assert.equal(signals.length, 2);
    cancel();
    assert.equal(signals[1].aborted, true);
    resolve('completed');
    await Promise.resolve();
    t.mock.timers.tick(10000);
    assert.deepEqual(statuses, ['waiting'], 'late completion must not publish or restart polling');
    assert.equal(signals.length, 2);
  } finally {
    cancel();
  }
});

test('MiCloud a rejected send retains input only when the original sent channel is confirmed', () => {
  const restored = { channel: 'phone' as const, challengeSent: true, sendError: 'New send was rejected' };
  assert.equal(preserveTwofaCodeAfterSelect(restored, 'phone'), true);
  assert.equal(preserveTwofaCodeAfterSelect(restored, null), false);
  assert.equal(preserveTwofaCodeAfterSelect(restored, 'email'), false);
  assert.equal(preserveTwofaCodeAfterSelect({ ...restored, challengeSent: false }, 'phone'), false);
  assert.equal(preserveTwofaCodeAfterSelect({ ...restored, challengeSent: undefined }, 'phone'), false);
  assert.equal(preserveTwofaCodeAfterSelect({ ...restored, sendError: undefined }, 'phone'), false);
});

test('MiCloud resend uses only a bounded, positive server hint', () => {
  assert.equal(twofaResendDeadline(30, 10_000), 40_000);
  for (const wait of [undefined, 0, -1, 0.5, NaN, Infinity, 86401]) {
    assert.equal(twofaResendDeadline(wait, 10_000), 0);
  }
});

test('Shared Xiaomi login flow helpers handle both MiCloudApiError and SongloftApiError consistently', async () => {
  assert.equal(LoginRequestGate, SharedLoginRequestGate);
  assert.equal(startLoginStatusPolling, startSerialPolling);
  assert.equal(passwordAttemptRecovery, sharedPasswordAttemptRecovery);

  const factories = [
    (message: string, code: string | null, status: number) => new MiCloudApiError(message, code, status),
    (message: string, code: string | null, status: number) => new SongloftApiError(message, code, status),
  ];

  assert.equal(isXiaomiLoginApiError(new Error('plain')), false);
  assert.equal(isXiaomiLoginApiError({ code: 'LOGIN_FAILED', status: 401 }), false);

  for (const makeError of factories) {
    assert.equal(isXiaomiLoginApiError(makeError('err', 'LOGIN_FAILED', 401)), true);
    assert.equal(isXiaomiLoginApiError(makeError('err', null, 0)), true);

    for (const stage of ['captcha', 'twofa'] as const) {
      for (const [code, status] of [
        ['LOGIN_FLOW_BUSY', 409],
        ['LOGIN_INVALID_CODE', 400],
        ['LOGIN_2FA_WRONG', 400],
      ] as const) {
        assert.equal(sharedPasswordAttemptRecovery(makeError('retry', code, status), stage), 'keep');
      }
      for (const [code, status] of [
        ['LOGIN_FAILED', 401],
        ['LOGIN_FLOW_NOT_FOUND', 404],
        ['LOGIN_2FA_SEND_FAILED', 502],
      ] as const) {
        assert.equal(sharedPasswordAttemptRecovery(makeError('fatal', code, status), stage), 'restart');
      }
    }

    for (const [code, status] of [['NETWORK_ERROR', 0], ['TIMEOUT', 0], [null, 502]] as const) {
      assert.equal(sharedPasswordAttemptRecovery(makeError('unknown', code, status), 'captcha'), 'refresh');
      assert.equal(sharedPasswordAttemptRecovery(makeError('unknown', code, status), 'twofa'), 'check-account');
    }

    const controller = new AbortController();
    let seenPath = '';
    let seenSignal: AbortSignal | undefined;
    const expired = await sharedPollTwofaPushStatus(
      'flow-expired',
      'auth/password/twofa-status',
      async (reqPath, signal) => {
        seenPath = reqPath;
        seenSignal = signal;
        throw makeError('expired', 'LOGIN_FLOW_NOT_FOUND', 404);
      },
      controller.signal,
    );
    assert.equal(seenPath, 'auth/password/twofa-status?flowId=flow-expired');
    assert.equal(seenSignal, controller.signal);
    assert.equal(expired?.status, 'expired');
    assert.equal(expired?.terminal, true);

    const transient = await sharedPollTwofaPushStatus(
      'flow-net',
      'accounts/login-password/twofa-status',
      async () => {
        throw makeError('network', 'NETWORK_ERROR', 0);
      },
    );
    assert.equal(transient, null);
  }

  assert.equal(sharedPasswordAttemptRecovery(new Error('unexpected'), 'captcha'), 'refresh');
  assert.equal(sharedPasswordAttemptRecovery(new Error('unexpected'), 'twofa'), 'check-account');
});
