import test from 'node:test';
import assert from 'node:assert/strict';
import {
  normalizeHubAuthSecurityStatus,
  resolveAuthSecurityRecoveryHint,
} from './authSecurityState.ts';

test('normalizeHubAuthSecurityStatus handles healthy, corrupted, and malformed payloads', () => {
  assert.deepEqual(
    normalizeHubAuthSecurityStatus({ ok: true, customPasswordConfigured: true }),
    {
      customPasswordConfigured: true,
      corrupted: false,
      error: '',
    },
  );

  assert.deepEqual(
    normalizeHubAuthSecurityStatus({
      ok: true,
      customPasswordConfigured: true,
      sessionToken: 'tok',
      csrfToken: 'csrf',
    }),
    {
      customPasswordConfigured: true,
      corrupted: false,
      error: '',
    },
  );

  assert.deepEqual(
    normalizeHubAuthSecurityStatus({
      ok: true,
      customPasswordConfigured: false,
      corrupted: true,
      error: '  管理密码记录损坏，请重新设置密码  ',
    }),
    {
      customPasswordConfigured: false,
      corrupted: true,
      error: '管理密码记录损坏，请重新设置密码',
    },
  );

  assert.deepEqual(
    normalizeHubAuthSecurityStatus({
      ok: true,
      customPasswordConfigured: false,
      corrupted: true,
      error: '   ',
    }),
    {
      customPasswordConfigured: false,
      corrupted: true,
      error: '管理密码记录损坏，请重新设置密码',
    },
  );

  assert.equal(normalizeHubAuthSecurityStatus({ ok: false, corrupted: true }), null);
  assert.equal(normalizeHubAuthSecurityStatus(null), null);
  assert.equal(normalizeHubAuthSecurityStatus([]), null);
  assert.equal(normalizeHubAuthSecurityStatus('corrupted'), null);
});

test('resolveAuthSecurityRecoveryHint distinguishes app-embedded and lan-direct guidance', () => {
  const lanHint = resolveAuthSecurityRecoveryHint('lan-direct');
  assert.match(lanHint, /立即重置密码/);
  assert.match(lanHint, /12 位/);

  const appHint = resolveAuthSecurityRecoveryHint('app-embedded');
  assert.match(appHint, /原厂免密入口/);
  assert.match(appHint, /局域网管理面板/);
  assert.match(appHint, /重新检测/);
});
