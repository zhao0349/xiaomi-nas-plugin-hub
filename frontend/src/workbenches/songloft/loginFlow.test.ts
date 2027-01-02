import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { getXiaomiQrPresentation } from '../../components/XiaomiAccountLoginModal.tsx';
import { openXiaomiAuthPopup, SongloftAccounts, SongloftLoginCode } from './accounts.tsx';
import { SongloftApiError, SongloftReads } from './client.ts';

test('Songloft QR authorization stays in account settings until opened and aligns with shared 4-tab modal', () => {
  const noop = () => {};
  const settings = renderToStaticMarkup(React.createElement(SongloftAccounts, { revision: 0, onRefresh: noop, onLogout: noop }));
  assert.match(settings, /data-testid="sl-bind-account-btn"[^>]*>绑定小米账号/);
  assert.doesNotMatch(settings, /sl-login-dialog|sl-open-auth-link|sl-copy-auth-link|sl-account-list/);
  const boundCache = new Map([
    ['accounts', { data: { accounts: [{ id: '10001', name: '10****01', loggedIn: true }] }, checked: Date.now(), revision: 0 }],
  ]);
  const boundSettings = renderToStaticMarkup(
    React.createElement(
      SongloftReads.Provider,
      { value: boundCache },
      React.createElement(SongloftAccounts, { revision: 0, onRefresh: noop, onLogout: noop }),
    ),
  );
  assert.match(boundSettings, /data-testid="sl-account-list"/);
  assert.match(boundSettings, /data-testid="sl-logout-account-10001"[^>]*>退出登录/);
  assert.match(boundSettings, /data-testid="sl-bind-account-btn"[^>]*>绑定其他账号/);
  const login = { accountId: 'sample', loginUrl: 'https://example.invalid/authorization', qrUrl: '' };
  const html = renderToStaticMarkup(React.createElement(SongloftLoginCode, { login, onInvalid: noop, qrStatus: 'waiting' }));
  assert.match(html, /role="img"[^>]*shape-rendering="crispEdges"/);
  assert.match(html, /class="xiaomi-login-status-pill" role="status">等待授权中<\/span>/);
  assert.match(html, /请使用小米手机「扫一扫」或「设置 → 小米账号」扫码确认/);
  assert.doesNotMatch(html, /等待授权中…|sl-copy-auth-link|sl-open-auth-link|target="_blank"|系统浏览器/);

  const imageOnly = renderToStaticMarkup(React.createElement(SongloftLoginCode, {
    login: { ...login, loginUrl: '', qrUrl: 'data:image/png;base64,AA==' }, onInvalid: noop,
    qrStatus: 'scanned',
  }));
  assert.match(imageOnly, /alt="小米账号登录二维码"/);
  assert.match(imageOnly, /class="xiaomi-login-status-pill" role="status">已扫码，待确认<\/span>/);
  assert.match(imageOnly, /已扫码，请在手机上点击「确认登录」/);
  assert.doesNotMatch(imageOnly, /sl-open-auth-link|sl-copy-auth-link/);

  assert.equal(getXiaomiQrPresentation('waiting').badge, '等待授权中');
  assert.equal(getXiaomiQrPresentation('loading').badge, '');
  assert.equal(getXiaomiQrPresentation('expired').badge, '');

  const opened: Array<{ url: string; target: string; features: string }> = [];
  const fakeWin = {
    screenX: 100, screenY: 50, outerWidth: 1200, outerHeight: 800,
    open: (url: string, target: string, features: string) => {
      opened.push({ url, target, features });
      return null;
    },
  };
  assert.equal(openXiaomiAuthPopup('https://account.xiaomi.com/pass/serviceLogin?sid=mijia', fakeWin), true);
  assert.equal(opened.length, 1);
  assert.equal(opened[0].target, '_blank');
  assert.match(opened[0].features, /popup=yes,width=480,height=680,left=460,top=110,.*noopener,noreferrer/);
  assert.equal(openXiaomiAuthPopup('https://evil.example/pass/serviceLogin', fakeWin), false);
  assert.equal(opened.length, 1);

  const apiErr = new SongloftApiError('会话已过期', 'LOGIN_FLOW_NOT_FOUND', 404);
  assert.equal(apiErr.code, 'LOGIN_FLOW_NOT_FOUND');
  assert.equal(apiErr.status, 404);
  assert.equal(apiErr.name, 'SongloftApiError');
});

test('Songloft cancellation invalidates an old poll immediately and waits for remote settlement once', async () => {
  const { BindingAttempt } = await import('./bindingAttempt');
  for (const reachesServer of [true, false]) {
    let acknowledge!: () => void;
    let calls = 0;
    const flow = new BindingAttempt(id => {
      calls++; assert.equal(id, 'old');
      return new Promise<void>((resolve, reject) => { acknowledge = reachesServer ? resolve : reject; });
    });
    assert.ok(flow.attach('old'));
    const pending = flow.cancel();
    assert.equal(flow.signal.aborted, true);
    assert.equal(flow.cancel(), pending, 'unmount or a late poll cannot submit another cancellation');
    assert.equal(calls, 1);
    acknowledge();
    assert.equal(await pending, reachesServer);
  }
});

test('Songloft abandoned creation cancels its own late QR session, never the next attempt', async () => {
  const { BindingAttempt } = await import('./bindingAttempt');
  const ids: string[] = [];
  const send = async (id: string) => { ids.push(id); };
  const abandoned = new BindingAttempt(send);
  await abandoned.cancel();
  const next = new BindingAttempt(send);
  assert.equal(next.attach('new'), true);
  assert.equal(abandoned.attach('old'), false);
  assert.deepEqual(ids, ['old']);
  assert.equal(next.signal.aborted, false);
  next.finish();
  await next.cancel();
  assert.deepEqual(ids, ['old'], 'a terminal successful session must not be cancelled');
});
