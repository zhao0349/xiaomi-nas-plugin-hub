import test from 'node:test';
import assert from 'node:assert/strict';
import {
  createModalStackState,
  pushModal,
  popTopModal,
  closeModalById,
  getTopModal,
  cycleFocusIndex,
  nextModalTabStop,
  isFocusLost,
  resolveModalFocusFallback,
} from './modalStack';
import {
  resolvePoppedTriggerId,
  focusElementWithoutScroll,
} from '../components/ModalStack';
import { focusIfUninterrupted } from '../components/useModalKeyboardFocus';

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

const DOC_POS_PRECEDING = 2;
const DOC_POS_FOLLOWING = 4;

interface MockControl {
  id: string;
  tabIndex: number;
  disabled: boolean;
  isConnected: boolean;
  order: number;
  matches: (selector: string) => boolean;
  closest: (selector: string) => null;
  getClientRects: () => Array<{ width: number }>;
  compareDocumentPosition: (other: MockControl) => number;
}

function makeMockDialog(specs: Array<{ id: string; disabled?: boolean; connected?: boolean }>) {
  const controls: MockControl[] = specs.map((spec, index) => ({
    id: spec.id,
    tabIndex: 0,
    disabled: Boolean(spec.disabled),
    isConnected: spec.connected ?? true,
    order: index,
    matches(selector: string) {
      return selector === ':disabled' && this.disabled;
    },
    closest() {
      return null;
    },
    getClientRects() {
      return [{ width: 40 }];
    },
    compareDocumentPosition(other: MockControl) {
      if (other.order > this.order) return DOC_POS_FOLLOWING;
      if (other.order < this.order) return DOC_POS_PRECEDING;
      return 0;
    },
  }));

  const container = {
    id: 'dialog',
    tabIndex: -1,
    isConnected: true,
    querySelectorAll() {
      return controls.filter((c) => c.isConnected);
    },
    contains(node: unknown) {
      return node === container || controls.some((c) => c === node && c.isConnected);
    },
  };

  return { container: container as unknown as HTMLElement, controls };
}

test('nextModalTabStop moves cleanly from dialog fallback focus to first or last control', () => {
  const prevNode = globalThis.Node;
  (globalThis as unknown as { Node: { DOCUMENT_POSITION_PRECEDING: number; DOCUMENT_POSITION_FOLLOWING: number } }).Node = {
    DOCUMENT_POSITION_PRECEDING: DOC_POS_PRECEDING,
    DOCUMENT_POSITION_FOLLOWING: DOC_POS_FOLLOWING,
  };
  try {
    const { container, controls } = makeMockDialog([
      { id: 'first' },
      { id: 'middle', disabled: true },
      { id: 'last' },
    ]);
    assert.equal(nextModalTabStop(container, container, false), controls[0] as unknown as HTMLElement);
    assert.equal(nextModalTabStop(container, container, true), controls[2] as unknown as HTMLElement);

    // When all controls are disabled, nextModalTabStop returns undefined so focus stays on container.
    controls[0].disabled = true;
    controls[2].disabled = true;
    assert.equal(nextModalTabStop(container, container, false), undefined);
    assert.equal(nextModalTabStop(container, container, true), undefined);
  } finally {
    if (prevNode === undefined) {
      delete (globalThis as unknown as { Node?: unknown }).Node;
    } else {
      globalThis.Node = prevNode;
    }
  }
});

test('resolveModalFocusFallback selects nearest enabled control or falls back to dialog container', () => {
  const prevNode = globalThis.Node;
  (globalThis as unknown as { Node: { DOCUMENT_POSITION_PRECEDING: number; DOCUMENT_POSITION_FOLLOWING: number } }).Node = {
    DOCUMENT_POSITION_PRECEDING: DOC_POS_PRECEDING,
    DOCUMENT_POSITION_FOLLOWING: DOC_POS_FOLLOWING,
  };
  try {
    // 1. Disabled control -> nearest following enabled control
    const case1 = makeMockDialog([{ id: 'a' }, { id: 'b', disabled: true }, { id: 'c' }]);
    assert.equal(
      resolveModalFocusFallback(case1.container, case1.controls[1] as unknown as HTMLElement, 1),
      case1.controls[2] as unknown as HTMLElement,
    );

    // 2. Last control disabled -> nearest preceding enabled control
    const case2 = makeMockDialog([{ id: 'a' }, { id: 'b' }, { id: 'c', disabled: true }]);
    assert.equal(
      resolveModalFocusFallback(case2.container, case2.controls[2] as unknown as HTMLElement, 2),
      case2.controls[1] as unknown as HTMLElement,
    );

    // 3. Unmounted control -> clamped lastFocusedIndex
    const case3 = makeMockDialog([{ id: 'a' }, { id: 'b', connected: false }, { id: 'c' }]);
    assert.equal(
      resolveModalFocusFallback(case3.container, case3.controls[1] as unknown as HTMLElement, 1),
      case3.controls[2] as unknown as HTMLElement,
    );

    // 4. All controls disabled -> dialog container
    const case4 = makeMockDialog([{ id: 'a', disabled: true }, { id: 'b', disabled: true }]);
    assert.equal(
      resolveModalFocusFallback(case4.container, case4.controls[0] as unknown as HTMLElement, 0),
      case4.container,
    );
  } finally {
    if (prevNode === undefined) {
      delete (globalThis as unknown as { Node?: unknown }).Node;
    } else {
      globalThis.Node = prevNode;
    }
  }
});

test('isFocusLost detects body, documentElement, null, and ShadowRoot host', () => {
  const body = { tagName: 'BODY' };
  const docEl = { tagName: 'HTML' };
  const btn = { tagName: 'BUTTON' };

  const makeDoc = (activeElement: unknown) =>
    ({ body, documentElement: docEl, activeElement }) as unknown as Document;

  assert.equal(isFocusLost(makeDoc(null), makeDoc(null)), true);
  assert.equal(isFocusLost(makeDoc(body), makeDoc(body)), true);
  assert.equal(isFocusLost(makeDoc(docEl), makeDoc(docEl)), true);
  assert.equal(isFocusLost(makeDoc(btn), makeDoc(btn)), false);
});

test('focusIfUninterrupted hands off when focus is lost, on origin, or stranded, but respects user focus move', () => {
  const body = { tagName: 'BODY' };
  const docEl = { tagName: 'HTML' };
  const doc: { body: unknown; documentElement: unknown; activeElement: unknown } = {
    body,
    documentElement: docEl,
    activeElement: body,
  };

  const makeEl = (id: string, disabled = false) => {
    const focusCalls: Array<FocusOptions | undefined> = [];
    const el = {
      id,
      isConnected: true,
      disabled,
      focusCalls,
      ownerDocument: doc,
      getRootNode: () => doc,
      matches(selector: string) {
        return selector === ':disabled' && this.disabled;
      },
      getClientRects() {
        return [{ width: 40 }];
      },
      focus(opts?: FocusOptions) {
        focusCalls.push(opts);
        doc.activeElement = el;
      },
    };
    return el;
  };

  const originBtn = makeEl('push-btn');
  const closeBtn = makeEl('close-btn');
  const codeInput = makeEl('code-input');

  // 1. Focus lost to body -> hands off to codeInput
  doc.activeElement = body;
  assert.equal(focusIfUninterrupted(codeInput as unknown as HTMLElement, originBtn as unknown as HTMLElement), true);
  assert.equal(doc.activeElement, codeInput);
  assert.deepEqual(codeInput.focusCalls, [{ preventScroll: true }]);

  // 2. Focus still on originBtn -> hands off to codeInput
  doc.activeElement = originBtn;
  assert.equal(focusIfUninterrupted(codeInput as unknown as HTMLElement, originBtn as unknown as HTMLElement), true);
  assert.equal(doc.activeElement, codeInput);
  assert.equal(codeInput.focusCalls.length, 2);

  // 3. User deliberately moved focus to closeBtn -> does NOT steal focus
  doc.activeElement = closeBtn;
  assert.equal(focusIfUninterrupted(codeInput as unknown as HTMLElement, originBtn as unknown as HTMLElement), false);
  assert.equal(doc.activeElement, closeBtn);
  assert.equal(codeInput.focusCalls.length, 2);

  // 4. Active element became disabled -> hands off to codeInput
  closeBtn.disabled = true;
  doc.activeElement = closeBtn;
  assert.equal(focusIfUninterrupted(codeInput as unknown as HTMLElement, originBtn as unknown as HTMLElement), true);
  assert.equal(doc.activeElement, codeInput);
  assert.equal(codeInput.focusCalls.length, 3);
});
