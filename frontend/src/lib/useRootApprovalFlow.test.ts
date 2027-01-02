import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { flushSync } from 'react-dom';
import { createRoot, type Root } from 'react-dom/client';
import {
  useRootApprovalFlow,
  type RootApprovalApi,
  type RootApprovalFlowCopy,
} from './useRootApprovalFlow';
import type { RootApprovalChallenge, RootApprovalStatus } from './rootApprovalState';

const TEST_COPY: RootApprovalFlowCopy = {
  detectedEnabled: 'detected-enabled',
  pendingExpiredOnExpiry: 'expired-on-expiry',
  pendingExpiredOnSilent: 'expired-on-silent',
  pendingExpiredOnManual: 'expired-on-manual',
  formatPendingStillWaiting: (sec) => `still-waiting-${sec}`,
  fetchStatusFailed: 'fetch-failed',
  initRequestFailed: 'init-request-failed',
  initRevokeFailed: 'init-revoke-failed',
  requestExpiredInModal: 'request-expired-in-modal',
  revokeExpiredInModal: 'revoke-expired-in-modal',
  confirmNotAcked: 'confirm-not-acked',
  confirmFailedInvalidated: 'confirm-failed-invalidated',
  confirmFailedRetryable: 'confirm-failed-retryable',
  submitRequestInvalidated: 'submit-request-invalidated',
  submitRequestFailed: 'submit-request-failed',
  submitRevokeInvalidated: 'submit-revoke-invalidated',
  submitRevokeFailed: 'submit-revoke-failed',
  formatRequestSubmittedPending: (code) => `pending-${code}`,
  requestSubmittedUpdated: 'request-updated',
  requestSubmittedFallbackRefresh: 'request-fallback',
  revokeSubmitted: 'revoked',
  cancelPendingSucceeded: 'cancelled-pending',
  cancelPendingFailed: 'cancel-pending-failed',
  copyCommandEmpty: () => 'empty',
  copyCommandCopied: () => 'copied',
  copyCommandFallback: (cmd) => `manual:${cmd}`,
};

function makeStatus(overrides: Partial<RootApprovalStatus> = {}): RootApprovalStatus {
  return {
    state: 'DISABLED',
    enabled: false,
    pendingCode: '',
    pendingExpiresAtMs: null,
    pendingRemainingSec: 0,
    enabledAtMs: null,
    expiresAtMs: null,
    enabledVia: null,
    updatedAtMs: 1000,
    sshApproveCommand: 'approve --code <CODE>',
    sshRequestCommand: 'request',
    sshRevokeCommand: 'revoke',
    ...overrides,
  };
}

function makeChallenge(kind: 'request' | 'revoke', minDelaySec = 0): RootApprovalChallenge {
  const now = Date.now();
  return {
    kind,
    challengeId: `cid-${kind}`,
    nonce: `nonce-${kind}`,
    issuedAtMs: now,
    expiresAtMs: now + 300_000,
    ttlSec: 300,
    minDelaySec,
  };
}

function createMinimalDom() {
  class FakeNode {
    nodeType = 1;
    nodeName = 'DIV';
    tagName = 'DIV';
    parentNode: FakeNode | null = null;
    childNodes: FakeNode[] = [];
    ownerDocument: FakeDocument;
    constructor(doc: FakeDocument, tag = 'DIV') {
      this.ownerDocument = doc;
      this.nodeName = tag;
      this.tagName = tag;
    }
    appendChild(child: FakeNode) {
      child.parentNode = this;
      this.childNodes.push(child);
      return child;
    }
    removeChild(child: FakeNode) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) this.childNodes.splice(idx, 1);
      child.parentNode = null;
      return child;
    }
    addEventListener() {}
    removeEventListener() {}
  }

  class FakeDocument {
    nodeType = 9;
    visibilityState = 'visible';
    defaultView: unknown = null;
    body: FakeNode;
    documentElement: FakeNode;
    constructor() {
      this.body = new FakeNode(this, 'BODY');
      this.documentElement = new FakeNode(this, 'HTML');
    }
    createElement(tag: string) {
      return new FakeNode(this, tag.toUpperCase());
    }
    createTextNode() {
      const n = new FakeNode(this, '#text');
      n.nodeType = 3;
      return n;
    }
    addEventListener() {}
    removeEventListener() {}
  }

  const doc = new FakeDocument();
  const win = {
    document: doc,
    HTMLIFrameElement: class {},
    setInterval: globalThis.setInterval.bind(globalThis),
    clearInterval: globalThis.clearInterval.bind(globalThis),
    setTimeout: globalThis.setTimeout.bind(globalThis),
    clearTimeout: globalThis.clearTimeout.bind(globalThis),
    requestAnimationFrame: (cb: () => void) => setTimeout(cb, 0) as unknown as number,
    cancelAnimationFrame: (id: number) => clearTimeout(id),
    addEventListener() {},
    removeEventListener() {},
  };
  doc.defaultView = win;
  return { doc, win, container: doc.createElement('div') };
}

async function drain() {
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
}

test('useRootApprovalFlow handles request -> conflict recovery -> cancel on close', async () => {
  const prevWin = (globalThis as Record<string, unknown>).window;
  const prevDoc = (globalThis as Record<string, unknown>).document;
  const { doc, win, container } = createMinimalDom();
  (globalThis as Record<string, unknown>).window = win;
  (globalThis as Record<string, unknown>).document = doc;

  const notices: string[] = [];
  const cancelled: Array<{ action: string; challengeId: string }> = [];
  let fetchCount = 0;
  let currentServerStatus = makeStatus({ state: 'DISABLED' });

  const api: RootApprovalApi = {
    fetchStatus: async () => {
      fetchCount += 1;
      return { ok: true, data: { status: currentServerStatus } };
    },
    initChallenge: async (action) => ({
      ok: true,
      data: { challenge: makeChallenge(action, 0) },
    }),
    confirmRequest: async () => {
      currentServerStatus = makeStatus({
        state: 'PENDING',
        pendingCode: 'SYNC-9999',
        pendingRemainingSec: 300,
      });
      return {
        ok: false,
        error: 'already pending',
        errorCode: 'DEVELOPER_MODE_ALREADY_PENDING',
      };
    },
    submitAction: async () => ({
      ok: true,
      data: { status: makeStatus({ state: 'ENABLED', enabled: true }) },
    }),
    cancelChallenge: async (action, triplet) => {
      cancelled.push({ action, challengeId: triplet.challengeId });
    },
    cancelPending: async () => {
      currentServerStatus = makeStatus({ state: 'DISABLED' });
      return { ok: true, data: { status: currentServerStatus } };
    },
  };

  let latest: ReturnType<typeof useRootApprovalFlow> | null = null;
  function Harness() {
    latest = useRootApprovalFlow({
      autoFetchOnMount: true,
      errorCodePrefix: 'DEVELOPER_MODE',
      scrollContainerSelector: '.hg-modal-body',
      api,
      copy: TEST_COPY,
      notify: (msg) => notices.push(msg),
    });
    return null;
  }

  let root: Root | null = null;
  try {
    root = createRoot(container as unknown as HTMLElement);
    flushSync(() => {
      root!.render(React.createElement(Harness));
    });
    await drain();

    assert.ok(latest);
    const flow = () => latest!;
    assert.equal(fetchCount, 1);
    assert.equal(flow().status?.state, 'DISABLED');

    // Open request modal -> init challenge
    await flow().open();
    await drain();
    assert.equal(flow().action, 'request');
    assert.equal(flow().ready, true);

    // Confirm triggers 409 DEVELOPER_MODE_ALREADY_PENDING -> invalidates challenge and refreshes status
    await flow().acknowledge(true);
    await drain();
    assert.equal(flow().invalidated, true);
    assert.equal(flow().modalError, 'already pending');
    assert.equal(flow().status?.state, 'PENDING');
    assert.equal(flow().status?.pendingCode, 'SYNC-9999');
    assert.ok(fetchCount >= 2);

    // Closing invalidated modal does NOT call cancelChallenge
    await flow().close();
    await drain();
    assert.equal(flow().action, null);
    assert.equal(cancelled.length, 0);

    // Cancel pending transitions back to DISABLED
    await flow().cancelPending();
    await drain();
    assert.equal(flow().status?.state, 'DISABLED');
    assert.ok(notices.includes('cancelled-pending'));

    // Opening and closing an active valid challenge cancels it on backend
    await flow().openAction('revoke');
    await drain();
    assert.equal(flow().action, 'revoke');
    await flow().close();
    await drain();
    assert.deepEqual(cancelled, [{ action: 'revoke', challengeId: 'cid-revoke' }]);
  } finally {
    if (root) {
      flushSync(() => root!.unmount());
      await drain();
    }
    (globalThis as Record<string, unknown>).window = prevWin;
    (globalThis as Record<string, unknown>).document = prevDoc;
  }
});
