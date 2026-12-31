import test from 'node:test';
import assert from 'node:assert/strict';
import {
  createModalStackState,
  pushModal,
  popTopModal,
  closeModalById,
  getTopModal,
  cycleFocusIndex,
  isFocusLost,
  resolveModalFocusFallback,
  resolveModalTabWrapTarget,
} from './modalStack';
import {
  resolvePoppedTriggerId,
  focusElementWithoutScroll,
} from '../components/ModalStack';

test('ModalStack pushes nested modals and pops only the topmost layer on Escape/backdrop', () => {
  let state = createModalStackState<{ pkgId: string }>();
  assert.equal(getTopModal(state), null);

  state = pushModal(state, {
    id: 'parent-form',
    title: '新建备份任务',
    triggerElementId: 'btn-new-task',
    payload: { pkgId: 'webdav' },
  });
  state = pushModal(state, {
    id: 'child-dir-picker',
    title: '选择 NAS 目录',
    triggerElementId: 'btn-pick-dir',
    payload: { pkgId: 'webdav' },
  });

  assert.equal(state.stack.length, 2);
  assert.equal(getTopModal(state)?.id, 'child-dir-picker');

  // First Escape pops only child-dir-picker and records its triggerElementId
  state = popTopModal(state);
  assert.equal(state.stack.length, 1);
  assert.equal(getTopModal(state)?.id, 'parent-form');
  assert.equal(state.lastRestoredTriggerId, 'btn-pick-dir');

  // Second Escape pops parent-form and restores focus to btn-new-task
  state = popTopModal(state);
  assert.equal(state.stack.length, 0);
  assert.equal(getTopModal(state), null);
  assert.equal(state.lastRestoredTriggerId, 'btn-new-task');
});

test('closeModalById removes targeted modal and records triggerElementId', () => {
  let state = createModalStackState();
  state = pushModal(state, {
    id: 'uninstall-dockerctl',
    title: '卸载 Docker 控制台？',
    triggerElementId: 'uninstall-btn-dockerctl',
  });
  state = closeModalById(state, 'uninstall-dockerctl');
  assert.equal(state.stack.length, 0);
  assert.equal(state.lastRestoredTriggerId, 'uninstall-btn-dockerctl');
});

test('cycleFocusIndex wraps forward and backward within focusable controls', () => {
  assert.equal(cycleFocusIndex(0, 3, false), 1);
  assert.equal(cycleFocusIndex(2, 3, false), 0);
  assert.equal(cycleFocusIndex(0, 3, true), 2);
  assert.equal(cycleFocusIndex(2, 3, true), 1);
  assert.equal(cycleFocusIndex(0, 0, false), -1);
});

test('resolvePoppedTriggerId respects explicit override and falls back to popped entry trigger', () => {
  const outer = { id: 'upload', title: '自定义安装', triggerElementId: 'hubMoreMenuBtn' };
  const inner = { id: 'developer-mode', title: '开启开发者模式', triggerElementId: 'install-developer-mode-switch' };

  assert.equal(resolvePoppedTriggerId([outer, inner], [outer], 'install-developer-mode-banner'), 'install-developer-mode-banner');
  assert.equal(resolvePoppedTriggerId([outer, inner], [outer], null), 'install-developer-mode-switch');
  assert.equal(resolvePoppedTriggerId([outer], [], null), 'hubMoreMenuBtn');
  assert.equal(resolvePoppedTriggerId([outer], [outer, inner], 'ignored'), null);
});

test('focusElementWithoutScroll always passes preventScroll and never falls back to parameterless focus', () => {
  const calls: Array<FocusOptions | undefined> = [];
  const ok = focusElementWithoutScroll({
    focus(opts?: FocusOptions) {
      calls.push(opts);
    },
  });
  assert.equal(ok, true);
  assert.deepEqual(calls, [{ preventScroll: true }]);

  const legacyCalls: Array<FocusOptions | undefined> = [];
  const legacyOk = focusElementWithoutScroll({
    focus(opts?: FocusOptions) {
      legacyCalls.push(opts);
      if (opts !== undefined) {
        throw new TypeError('options not supported');
      }
    },
  });
  assert.equal(legacyOk, false);
  assert.deepEqual(legacyCalls, [{ preventScroll: true }]);
  assert.equal(focusElementWithoutScroll(null), false);
});

test('resolveModalTabWrapTarget delegates internal Tab to browser and wraps only at boundaries', () => {
  const prevNode = globalThis.Node;
  (globalThis as unknown as { Node: { DOCUMENT_POSITION_PRECEDING: number; DOCUMENT_POSITION_FOLLOWING: number } }).Node = {
    DOCUMENT_POSITION_PRECEDING: 2,
    DOCUMENT_POSITION_FOLLOWING: 4,
  };

  try {
    const makeControl = (id: string, order: number) =>
      ({
        id,
        tagName: 'BUTTON',
        tabIndex: 0,
        isConnected: true,
        hidden: false,
        disabled: false,
        style: {},
        parentElement: null,
        getAttribute: () => null,
        hasAttribute: () => false,
        getClientRects: () => [],
        compareDocumentPosition(other: { _order: number }) {
          return other._order > order ? 4 : other._order < order ? 2 : 0;
        },
        _order: order,
      }) as unknown as HTMLElement & { _order: number };

    const first = makeControl('first', 1);
    const middle = makeControl('middle', 2);
    const last = makeControl('last', 3);
    const outside = makeControl('outside', 99);
    const controls = [first, middle, last];

    const container = {
      id: 'dialog',
      isConnected: true,
      getClientRects: () => [],
      querySelectorAll: () => controls,
      contains(node: HTMLElement | null) {
        return node === (container as unknown as HTMLElement) || controls.includes(node as never);
      },
      compareDocumentPosition(other: { _order: number }) {
        return other._order > 0 ? 4 : 0;
      },
      _order: 0,
    } as unknown as HTMLElement;

    // Internal Tab/Shift+Tab returns null so native browser handles focus & scrolling
    assert.equal(resolveModalTabWrapTarget(container, first, false), null);
    assert.equal(resolveModalTabWrapTarget(container, middle, false), null);
    assert.equal(resolveModalTabWrapTarget(container, middle, true), null);
    assert.equal(resolveModalTabWrapTarget(container, last, true), null);

    // Boundary Tab/Shift+Tab wraps between last and first
    assert.equal(resolveModalTabWrapTarget(container, last, false), first);
    assert.equal(resolveModalTabWrapTarget(container, first, true), last);

    // Outside focus wraps into container
    assert.equal(resolveModalTabWrapTarget(container, outside, false), first);
    assert.equal(resolveModalTabWrapTarget(container, outside, true), last);

    // Container itself (tabindex=-1): Tab lets native move into first, Shift+Tab wraps to last
    assert.equal(resolveModalTabWrapTarget(container, container, false), null);
    assert.equal(resolveModalTabWrapTarget(container, container, true), last);

    // Empty container falls back to container itself
    const emptyContainer = {
      ...container,
      querySelectorAll: () => [],
      contains: (node: HTMLElement | null) => node === (emptyContainer as unknown as HTMLElement),
    } as unknown as HTMLElement;
    assert.equal(resolveModalTabWrapTarget(emptyContainer, emptyContainer, false), emptyContainer);
    assert.equal(resolveModalTabWrapTarget(emptyContainer, emptyContainer, true), emptyContainer);
  } finally {
    if (prevNode === undefined) {
      delete (globalThis as unknown as { Node?: unknown }).Node;
    } else {
      globalThis.Node = prevNode;
    }
  }
});

test('isFocusLost detects null, body, documentElement, and disconnected active elements', () => {
  const body = { tagName: 'BODY', isConnected: true } as unknown as HTMLElement;
  const html = { tagName: 'HTML', isConnected: true } as unknown as HTMLElement;
  const activeBtn = { tagName: 'BUTTON', isConnected: true } as unknown as HTMLElement;
  const detachedBtn = { tagName: 'BUTTON', isConnected: false } as unknown as HTMLElement;
  const doc = { body, documentElement: html };

  assert.equal(isFocusLost(null, doc), true);
  assert.equal(isFocusLost(body, doc), true);
  assert.equal(isFocusLost(html, doc), true);
  assert.equal(isFocusLost(detachedBtn, doc), true);
  assert.equal(isFocusLost(activeBtn, doc), false);
});

test('resolveModalFocusFallback returns nearest remaining control or container when empty', () => {
  const makeControl = (id: string) =>
    ({
      id,
      tagName: 'BUTTON',
      tabIndex: 0,
      isConnected: true,
      hidden: false,
      disabled: false,
      style: {},
      parentElement: null,
      getAttribute: () => null,
      hasAttribute: () => false,
      getClientRects: () => [],
    }) as unknown as HTMLElement;

  const first = makeControl('first');
  const second = makeControl('second');
  const container = {
    id: 'panel',
    isConnected: true,
    getClientRects: () => [],
    querySelectorAll: () => [first, second],
  } as unknown as HTMLElement;

  assert.equal(resolveModalFocusFallback(container, -1), first);
  assert.equal(resolveModalFocusFallback(container, 0), first);
  assert.equal(resolveModalFocusFallback(container, 1), second);
  assert.equal(resolveModalFocusFallback(container, 5), second);

  const emptyContainer = {
    ...container,
    querySelectorAll: () => [],
  } as unknown as HTMLElement;
  assert.equal(resolveModalFocusFallback(emptyContainer, 0), emptyContainer);
});
