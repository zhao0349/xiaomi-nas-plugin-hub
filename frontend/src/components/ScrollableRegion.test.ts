import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  ScrollableRegion,
  assignRef,
  getScrollableRegionAriaProps,
  isElementOverflowing,
  observeElementOverflow,
  type OverflowMetrics,
  type ResizeObserverCtorLike,
} from './ScrollableRegion';
import {
  XiaomiAccountLoginModal,
  XiaomiLoginRedirectPanel,
  selectElementText,
} from './XiaomiAccountLoginModal';

test('isElementOverflowing detects vertical and horizontal overflow and ignores exact-fit or zero-geometry boxes', () => {
  assert.equal(isElementOverflowing(null), false);
  assert.equal(isElementOverflowing(undefined), false);
  assert.equal(isElementOverflowing({ scrollHeight: 0, clientHeight: 0, scrollWidth: 0, clientWidth: 0 }), false);
  assert.equal(isElementOverflowing({ scrollHeight: 120, clientHeight: 120, scrollWidth: 300, clientWidth: 300 }), false);
  assert.equal(isElementOverflowing({ scrollHeight: 121, clientHeight: 120, scrollWidth: 300, clientWidth: 300 }), true);
  assert.equal(isElementOverflowing({ scrollHeight: 120, clientHeight: 120, scrollWidth: 320, clientWidth: 300 }), true);
});

test('observeElementOverflow measures on mount, reacts to ResizeObserver changes, disconnects on cleanup, and guards missing ResizeObserver', () => {
  const box = { scrollHeight: 80, clientHeight: 120, scrollWidth: 200, clientWidth: 200 } as unknown as Element & OverflowMetrics;
  const states: boolean[] = [];
  const resizeHook: { cb?: () => void } = {};
  let observedTarget: Element | null = null;
  let disconnected = false;

  class FakeResizeObserver {
    constructor(cb: () => void) {
      resizeHook.cb = cb;
    }
    observe(target: Element) {
      observedTarget = target;
    }
    disconnect() {
      disconnected = true;
    }
  }

  const cleanup = observeElementOverflow(
    box,
    (overflowing) => states.push(overflowing),
    FakeResizeObserver as unknown as ResizeObserverCtorLike,
  );
  assert.equal(observedTarget, box);
  assert.deepEqual(states, [false]);

  box.scrollHeight = 240;
  resizeHook.cb?.();
  assert.deepEqual(states, [false, true]);

  box.scrollHeight = 100;
  resizeHook.cb?.();
  assert.deepEqual(states, [false, true, false]);

  cleanup();
  assert.equal(disconnected, true);

  // Missing ResizeObserver (e.g. legacy test environments) still performs initial measurement safely.
  const noObserverStates: boolean[] = [];
  box.scrollHeight = 180;
  const noopCleanup = observeElementOverflow(box, (overflowing) => noObserverStates.push(overflowing), null);
  assert.deepEqual(noObserverStates, [true]);
  assert.doesNotThrow(() => noopCleanup());
});

test('assignRef forwards DOM nodes and unmount nulls to callback refs and RefObjects', () => {
  const fakeNode = { tagName: 'CODE' } as unknown as HTMLElement;
  const seen: Array<HTMLElement | null> = [];
  assignRef((node) => { seen.push(node); }, fakeNode);
  assignRef((node) => { seen.push(node); }, null);
  assert.deepEqual(seen, [fakeNode, null]);

  const refObj: React.RefObject<HTMLElement | null> = { current: null };
  assignRef(refObj, fakeNode);
  assert.equal(refObj.current, fakeNode);
  assignRef(refObj, null);
  assert.equal(refObj.current, null);
});

test('getScrollableRegionAriaProps applies tabIndex, role, and aria-label only when overflowing', () => {
  assert.deepEqual(getScrollableRegionAriaProps(false, '错误详情'), {});
  assert.deepEqual(getScrollableRegionAriaProps(true, '错误详情'), {
    tabIndex: 0,
    role: 'region',
    'aria-label': '错误详情',
  });
  assert.deepEqual(getScrollableRegionAriaProps(true, '授权链接'), {
    tabIndex: 0,
    role: 'region',
    'aria-label': '授权链接',
  });
});

test('ScrollableRegion renders polymorphic tags without extra Tab stops when non-overflowing and integrates with XiaomiAccountLoginModal and selectElementText', () => {
  const divHtml = renderToStaticMarkup(
    React.createElement(ScrollableRegion, { label: '错误详情', className: 'custom-box' }, '短消息'),
  );
  assert.match(divHtml, /^<div class="hg-scrollable-region custom-box">短消息<\/div>$/);
  assert.doesNotMatch(divHtml, /tabindex|role="region"|aria-label/);

  const pHtml = renderToStaticMarkup(
    React.createElement(ScrollableRegion, { as: 'p', label: '错误详情', className: 'mcb-footer-alert-text' }, '失败原因'),
  );
  assert.match(pHtml, /^<p class="hg-scrollable-region mcb-footer-alert-text">失败原因<\/p>$/);

  const modalHtml = renderToStaticMarkup(React.createElement(XiaomiAccountLoginModal, {
    isOpen: true,
    modalId: 'sr-login-modal',
    title: '登录',
    error: '单行错误提示',
    errorSequence: 1,
    errorTestId: 'sr-login-error',
    onClose: () => {},
    tabs: [{ id: 'redirect', label: '跳转登录' }],
    tab: 'redirect',
    onTabChange: () => {},
    actions: React.createElement('button', { type: 'button' }, '打开'),
    children: React.createElement(XiaomiLoginRedirectPanel, {
      loginUrl: 'https://account.xiaomi.com/pass/serviceLogin?sid=mijia',
      flowKey: 'flow-sr',
      statusBadge: '等待授权中',
      completionVerb: '登录',
      testIdPrefix: 'sr-demo',
    }),
  }));

  assert.match(modalHtml, /role="alert"[^>]*data-testid="sr-login-error"[^>]*><p class="hg-scrollable-region xiaomi-login-alert-text">单行错误提示<\/p>/);
  assert.match(modalHtml, /<code data-testid="sr-demo-auth-link-code" class="hg-scrollable-region xiaomi-login-url-code">https:\/\/account\.xiaomi\.com\/pass\/serviceLogin\?sid=mijia<\/code>/);
  assert.doesNotMatch(modalHtml, /tabindex="0"|role="region"/);

  // Verify clipboard fallback selection still works with the forwarded <code> element reference.
  let selectedTarget: unknown = null;
  let removedAll = false;
  let addedRange: unknown = null;
  const fakeRange = {
    selectNodeContents(node: Node) {
      selectedTarget = node;
    },
  };
  const fakeSelection = {
    removeAllRanges() {
      removedAll = true;
    },
    addRange(range: Range) {
      addedRange = range;
    },
    toString() {
      return 'https://account.xiaomi.com/pass/serviceLogin?sid=mijia';
    },
  };
  const codeNode = {
    childNodes: { length: 1 },
    ownerDocument: { createRange: () => fakeRange },
    getRootNode: () => ({ getSelection: () => fakeSelection }),
  };
  assert.equal(selectElementText(codeNode), true);
  assert.equal(selectedTarget, codeNode);
  assert.equal(removedAll, true);
  assert.equal(addedRange, fakeRange);
});
