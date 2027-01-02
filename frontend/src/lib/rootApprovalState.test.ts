import assert from 'node:assert/strict';
import test from 'node:test';
import {
  ROOT_APPROVAL_REQUEST_COUNTDOWN_SEC,
  ROOT_APPROVAL_REVOKE_COUNTDOWN_SEC,
  buildRootApprovalChallengeTriplet,
  canSubmitRootApprovalRequest,
  canSubmitRootApprovalRevoke,
  computeChallengeRemainingSec,
  computeRootApprovalPendingDeadlineMs,
  computeRootApprovalPendingRemainingSec,
  isRootApprovalChallengeInvalidatedError,
  isRootApprovalStateConflict,
  normalizeRootApprovalChallenge,
  normalizeRootApprovalPayload,
} from './rootApprovalState';

const DEFAULTS = {
  approve: 'approve-cmd',
  request: 'request-cmd',
  revoke: 'revoke-cmd',
};

test('normalizeRootApprovalPayload handles DISABLED, PENDING, and ENABLED snapshots', () => {
  assert.equal(normalizeRootApprovalPayload(null, DEFAULTS), null);

  const pending = normalizeRootApprovalPayload(
    {
      state: 'pending',
      pendingCode: 'ABCD-1234',
      pendingExpiresAtMs: 1_700_000_600_000,
      pendingRemainingSec: 42.9,
      updatedAtMs: 1_700_000_000_000,
    },
    DEFAULTS,
  );
  assert.ok(pending);
  assert.equal(pending.state, 'PENDING');
  assert.equal(pending.enabled, false);
  assert.equal(pending.pendingCode, 'ABCD-1234');
  assert.equal(pending.pendingRemainingSec, 42);
  assert.equal(pending.sshApproveCommand, 'approve-cmd');

  const enabled = normalizeRootApprovalPayload(
    {
      state: 'ENABLED',
      enabled: true,
      enabledVia: 'ssh_approve',
      enabledAtMs: 1_700_000_100_000,
      expiresAtMs: null,
      sshApproveCommand: 'custom-approve',
    },
    DEFAULTS,
  );
  assert.ok(enabled);
  assert.equal(enabled.state, 'ENABLED');
  assert.equal(enabled.enabled, true);
  assert.equal(enabled.enabledVia, 'ssh_approve');
  assert.equal(enabled.pendingCode, '');
  assert.equal(enabled.sshApproveCommand, 'custom-approve');
});

test('normalizeRootApprovalChallenge and triplet builder validate kind and bounds', () => {
  assert.equal(normalizeRootApprovalChallenge({ kind: 'revoke' }, 'request'), null);
  const challenge = normalizeRootApprovalChallenge(
    {
      kind: 'request',
      challengeId: 'cid-1',
      nonce: 'nonce-1',
      issuedAtMs: 1000,
      expiresAtMs: 301000,
      ttlSec: 300,
      minDelaySec: ROOT_APPROVAL_REQUEST_COUNTDOWN_SEC,
    },
    'request',
  );
  assert.ok(challenge);
  assert.deepEqual(buildRootApprovalChallengeTriplet(challenge), {
    challengeId: 'cid-1',
    nonce: 'nonce-1',
    issuedAtMs: 1000,
  });
  assert.equal(ROOT_APPROVAL_REVOKE_COUNTDOWN_SEC, 1);
});

test('conflict and invalidation predicates work for both DEVELOPER_MODE and HOST_PRIVILEGE prefixes', () => {
  for (const prefix of ['DEVELOPER_MODE', 'HOST_PRIVILEGE']) {
    assert.equal(isRootApprovalStateConflict(`${prefix}_ALREADY_PENDING`, prefix), true);
    assert.equal(isRootApprovalStateConflict(`${prefix}_ALREADY_ENABLED`, prefix), true);
    assert.equal(isRootApprovalStateConflict(`${prefix}_NOT_ENABLED`, prefix), true);
    assert.equal(isRootApprovalStateConflict(`${prefix}_ENABLED_REQUIRES_REVOKE`, prefix), true);
    assert.equal(isRootApprovalStateConflict(`${prefix}_CHALLENGE_EXPIRED`, prefix), false);

    assert.equal(isRootApprovalChallengeInvalidatedError(`${prefix}_CHALLENGE_INVALID`, prefix), true);
    assert.equal(isRootApprovalChallengeInvalidatedError(`${prefix}_CHALLENGE_EXPIRED`, prefix), true);
    assert.equal(isRootApprovalChallengeInvalidatedError(`${prefix}_ALREADY_ENABLED`, prefix), true);
    assert.equal(isRootApprovalChallengeInvalidatedError('OTHER_ERROR', prefix), false);
  }
});

test('remaining-time and submit guard calculations enforce countdown and ack rules', () => {
  assert.equal(computeChallengeRemainingSec(1000, 3500), 3);
  assert.equal(computeChallengeRemainingSec(4000, 3500), 0);

  const deadline = computeRootApprovalPendingDeadlineMs(
    { state: 'PENDING', pendingRemainingSec: 120 },
    10_000,
  );
  assert.equal(deadline, 130_000);
  assert.equal(computeRootApprovalPendingRemainingSec(129_100, deadline), 1);
  assert.equal(computeRootApprovalPendingRemainingSec(130_000, deadline), 0);

  assert.equal(
    canSubmitRootApprovalRequest({
      hasChallenge: true,
      invalidated: false,
      expired: false,
      countdownRemainingSec: 0,
      checkboxChecked: true,
      confirmAcked: true,
      confirmSending: false,
      submitting: false,
    }),
    true,
  );
  assert.equal(
    canSubmitRootApprovalRequest({
      hasChallenge: true,
      invalidated: false,
      expired: false,
      countdownRemainingSec: 1,
      checkboxChecked: true,
      confirmAcked: true,
      confirmSending: false,
      submitting: false,
    }),
    false,
  );
  assert.equal(
    canSubmitRootApprovalRevoke({
      hasChallenge: true,
      invalidated: false,
      expired: false,
      countdownRemainingSec: 0,
      submitting: false,
    }),
    true,
  );
});
