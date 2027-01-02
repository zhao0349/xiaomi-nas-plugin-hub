import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  DeveloperModeControl,
  DeveloperModeWarning,
  type useInstallDeveloperMode,
} from '../components/InstallDeveloperMode';
import {
  DEVELOPER_MODE_CLI_BASE,
  DeveloperModeApiError,
  extractApiErrorCode,
  formatDeveloperModeExpiry,
  isDeveloperModeChallengeInvalidatedError,
  isDeveloperModeStateConflict,
  normalizeDeveloperModePayload,
} from './developerModeState';
import {
  computeHostPrivilegePendingDeadlineMs,
  computeHostPrivilegePendingRemainingSec,
} from './pluginWorkbenches';

test('normalizeDeveloperModePayload handles invalid inputs and all three states', () => {
  assert.equal(normalizeDeveloperModePayload(null), null);
  assert.equal(normalizeDeveloperModePayload('bad'), null);

  const disabled = normalizeDeveloperModePayload({ state: 'DISABLED' });
  assert.ok(disabled);
  assert.equal(disabled.state, 'DISABLED');
  assert.equal(disabled.enabled, false);
  assert.equal(disabled.pendingCode, '');
  assert.equal(disabled.pendingRemainingSec, 0);
  assert.equal(disabled.enabledVia, null);
  assert.equal(disabled.sshApproveCommand, `${DEVELOPER_MODE_CLI_BASE} approve --code <CODE>`);
  assert.equal(disabled.sshRequestCommand, `${DEVELOPER_MODE_CLI_BASE} request`);
  assert.equal(disabled.sshRevokeCommand, `${DEVELOPER_MODE_CLI_BASE} revoke`);
  assert.equal(DEVELOPER_MODE_CLI_BASE.includes('cd '), false);

  const pending = normalizeDeveloperModePayload({
    state: 'pending',
    enabled: true,
    pendingCode: 'ABCD1234',
    pendingExpiresAtMs: 1_700_000_600_000,
    pendingRemainingSec: 599.8,
    enabledAtMs: 123,
    expiresAtMs: 456,
    enabledVia: 'ssh_approve',
    sshApproveCommand: `${DEVELOPER_MODE_CLI_BASE} approve --code ABCD1234`,
  });
  assert.ok(pending);
  assert.equal(pending.state, 'PENDING');
  assert.equal(pending.enabled, false);
  assert.equal(pending.pendingCode, 'ABCD1234');
  assert.equal(pending.pendingRemainingSec, 599);
  assert.equal(pending.enabledAtMs, null);
  assert.equal(pending.expiresAtMs, null);
  assert.equal(pending.enabledVia, null);
  assert.equal(pending.sshApproveCommand, `${DEVELOPER_MODE_CLI_BASE} approve --code ABCD1234`);

  const pendingNeg = normalizeDeveloperModePayload({
    state: 'PENDING',
    pendingCode: 'ABCD1234',
    pendingRemainingSec: -5,
  });
  assert.ok(pendingNeg);
  assert.equal(pendingNeg.pendingRemainingSec, 0);

  const enabled = normalizeDeveloperModePayload({
    state: 'ENABLED',
    enabled: true,
    pendingCode: 'SHOULD_CLEAR',
    pendingRemainingSec: 12,
    enabledAtMs: 1_700_000_000_000,
    expiresAtMs: 1_700_007_200_000,
    enabledVia: 'ssh_approve',
    updatedAtMs: 1_700_000_000_000,
  });
  assert.ok(enabled);
  assert.equal(enabled.state, 'ENABLED');
  assert.equal(enabled.enabled, true);
  assert.equal(enabled.pendingCode, '');
  assert.equal(enabled.pendingRemainingSec, 0);
  assert.equal(enabled.enabledAtMs, 1_700_000_000_000);
  assert.equal(enabled.expiresAtMs, 1_700_007_200_000);
  assert.equal(enabled.enabledVia, 'ssh_approve');
});

test('error-code helpers classify conflicts and invalidated challenges', () => {
  const err = new DeveloperModeApiError('conflict', {
    code: 'DEVELOPER_MODE_ALREADY_PENDING',
    status: 409,
  });
  assert.equal(extractApiErrorCode(err), 'DEVELOPER_MODE_ALREADY_PENDING');
  assert.equal(extractApiErrorCode({ code: ' DEVELOPER_MODE_CHALLENGE_EXPIRED ' }), 'DEVELOPER_MODE_CHALLENGE_EXPIRED');
  assert.equal(extractApiErrorCode(new Error('plain')), undefined);

  assert.equal(isDeveloperModeStateConflict('DEVELOPER_MODE_ALREADY_PENDING'), true);
  assert.equal(isDeveloperModeStateConflict('DEVELOPER_MODE_ALREADY_ENABLED'), true);
  assert.equal(isDeveloperModeStateConflict('DEVELOPER_MODE_NOT_ENABLED'), true);
  assert.equal(isDeveloperModeStateConflict('DEVELOPER_MODE_ENABLED_REQUIRES_REVOKE'), true);
  assert.equal(isDeveloperModeStateConflict('DEVELOPER_MODE_CHALLENGE_EXPIRED'), false);

  assert.equal(isDeveloperModeChallengeInvalidatedError('DEVELOPER_MODE_CHALLENGE_INVALID'), true);
  assert.equal(isDeveloperModeChallengeInvalidatedError('DEVELOPER_MODE_CHALLENGE_EXPIRED'), true);
  assert.equal(isDeveloperModeChallengeInvalidatedError('DEVELOPER_MODE_ALREADY_ENABLED'), true);
  assert.equal(isDeveloperModeChallengeInvalidatedError('DEVELOPER_MODE_COUNTDOWN_NOT_ELAPSED'), false);
  assert.equal(isDeveloperModeChallengeInvalidatedError(undefined), false);
});

test('formatDeveloperModeExpiry formats indefinite and bounded expiry timestamps', () => {
  assert.equal(formatDeveloperModeExpiry({ expiresAtMs: null }), '长期有效（直至手动关闭）');
  const formatted = formatDeveloperModeExpiry({ expiresAtMs: 1_700_000_000_000 });
  assert.ok(formatted.startsWith('临时有效期至 '));
});

test('pending deadline integrates cleanly with shared countdown helpers', () => {
  const status = normalizeDeveloperModePayload({
    state: 'PENDING',
    pendingCode: 'ZXCV5678',
    pendingRemainingSec: 120.9,
  });
  const t0 = 1_700_000_000_000;
  const deadline = computeHostPrivilegePendingDeadlineMs(status, t0);
  assert.equal(deadline, t0 + 120_000);
  assert.equal(computeHostPrivilegePendingRemainingSec(t0, deadline), 120);
  assert.equal(computeHostPrivilegePendingRemainingSec(t0 + 45_100, deadline), 75);
  assert.equal(computeHostPrivilegePendingRemainingSec(t0 + 120_000, deadline), 0);
});

type MockDeveloperMode = ReturnType<typeof useInstallDeveloperMode>;

function makeModeSnapshot(overrides: Partial<MockDeveloperMode>): MockDeveloperMode {
  return {
    status: normalizeDeveloperModePayload({ state: 'DISABLED' }),
    pendingRemainingSec: 0,
    syncUiMode: 'idle',
    mutationBusy: false,
    statusError: '',
    action: null,
    checked: false,
    modalLoading: false,
    confirmSending: false,
    submitting: false,
    invalidated: false,
    modalError: '',
    expired: false,
    remaining: 0,
    canSubmit: false,
    ready: false,
    bannerRef: { current: null },
    bannerHighlighted: false,
    refresh: async () => null,
    open: async () => {},
    close: async () => {},
    acknowledge: async () => {},
    copyCommand: async () => {},
    cancelPending: async () => {},
    submit: async () => {},
    ...overrides,
  };
}

test('DeveloperModeControl and DeveloperModeWarning render all three states and error alerts cleanly', () => {
  const disabledHtml = renderToStaticMarkup(
    React.createElement(DeveloperModeControl, { mode: makeModeSnapshot({}), disabled: false }),
  );
  assert.ok(disabledHtml.includes('id="install-developer-mode-switch"'));
  assert.ok(!disabledHtml.includes('data-testid="hub-developer-mode-banner"'));
  assert.ok(!disabledHtml.includes('data-testid="hub-developer-mode-enabled-banner"'));

  const pendingStatus = normalizeDeveloperModePayload({
    state: 'PENDING',
    pendingCode: 'ABCD1234',
    pendingRemainingSec: 590,
    sshApproveCommand: `${DEVELOPER_MODE_CLI_BASE} approve --code ABCD1234`,
  });
  const pendingHtml = renderToStaticMarkup(
    React.createElement(DeveloperModeControl, {
      mode: makeModeSnapshot({ status: pendingStatus, pendingRemainingSec: 590 }),
      disabled: false,
    }),
  );
  assert.ok(pendingHtml.includes('id="install-developer-mode-banner"'));
  assert.ok(pendingHtml.includes('class="hg-modal-warn-box hg-dev-mode-banner"'));
  assert.ok(pendingHtml.includes('tabindex="-1"'));
  assert.ok(pendingHtml.includes('hg-host-priv-code-chip'));
  assert.ok(pendingHtml.includes('hg-host-priv-cmd-code'));
  assert.ok(pendingHtml.includes('ABCD1234'));
  assert.ok(pendingHtml.includes('剩余有效期 590 秒'));
  assert.ok(pendingHtml.includes('data-testid="hub-developer-mode-copy-cmd-btn"'));
  assert.ok(pendingHtml.includes('data-testid="hub-developer-mode-refresh-btn"'));
  assert.ok(pendingHtml.includes('data-testid="hub-developer-mode-cancel-btn"'));

  const pendingSyncingHtml = renderToStaticMarkup(
    React.createElement(DeveloperModeControl, {
      mode: makeModeSnapshot({ status: pendingStatus, pendingRemainingSec: 0, syncUiMode: 'expiry' }),
      disabled: false,
    }),
  );
  assert.ok(pendingSyncingHtml.includes('授权码已到期，正在同步状态…'));

  const pendingExpiredHtml = renderToStaticMarkup(
    React.createElement(DeveloperModeControl, {
      mode: makeModeSnapshot({ status: pendingStatus, pendingRemainingSec: 0, syncUiMode: 'idle' }),
      disabled: false,
    }),
  );
  assert.ok(pendingExpiredHtml.includes('授权码可能已过期，请刷新状态或重新申请'));

  const enabledIndefiniteHtml = renderToStaticMarkup(
    React.createElement(DeveloperModeControl, {
      mode: makeModeSnapshot({
        status: normalizeDeveloperModePayload({
          state: 'ENABLED',
          enabled: true,
          enabledAtMs: 1_700_000_000_000,
          expiresAtMs: null,
          enabledVia: 'ssh_approve',
        }),
      }),
      disabled: false,
    }),
  );
  assert.ok(enabledIndefiniteHtml.includes('data-testid="hub-developer-mode-enabled-banner"'));
  assert.ok(enabledIndefiniteHtml.includes('class="hg-modal-danger-box hg-dev-mode-banner"'));
  assert.ok(enabledIndefiniteHtml.includes('长期有效（直至手动关闭）'));

  const enabledBoundedHtml = renderToStaticMarkup(
    React.createElement(DeveloperModeControl, {
      mode: makeModeSnapshot({
        status: normalizeDeveloperModePayload({
          state: 'ENABLED',
          enabled: true,
          enabledAtMs: 1_700_000_000_000,
          expiresAtMs: 1_700_007_200_000,
          enabledVia: 'ssh_approve',
        }),
      }),
      disabled: false,
    }),
  );
  assert.ok(enabledBoundedHtml.includes('临时有效期至 '));

  const requestWarnInvalidatedHtml = renderToStaticMarkup(
    React.createElement(DeveloperModeWarning, {
      mode: makeModeSnapshot({ action: 'request', invalidated: true, ready: false }),
    }),
  );
  assert.ok(requestWarnInvalidatedHtml.includes('高风险操作提醒'));
  assert.ok(requestWarnInvalidatedHtml.includes('id="install-developer-mode-ack"'));
  assert.ok(requestWarnInvalidatedHtml.includes('data-testid="hub-developer-mode-modal-error"'));

  const revokeWarnHtml = renderToStaticMarkup(
    React.createElement(DeveloperModeWarning, {
      mode: makeModeSnapshot({ action: 'revoke', ready: true }),
    }),
  );
  assert.ok(revokeWarnHtml.includes('关闭开发者模式后：'));
  assert.ok(!revokeWarnHtml.includes('data-testid="hub-developer-mode-modal-error"'));
});
