import test from 'node:test';
import assert from 'node:assert/strict';
import {
  createModalStackState,
  pushModal,
  popTopModal,
  closeModalById,
  getTopModal,
  cycleFocusIndex,
  tabbableControls,
  nextModalTabStop,
  trapModalTabKey,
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

interface FakeElementOptions {
  id: string;
  order?: number;
  tabIndex?: number;
  disabled?: boolean;
  inert?: boolean;
  ariaHidden?: boolean;
  collapsedDetailsChild?: boolean;
  visible?: boolean;
}

function makeFakeElement(opts: FakeElementOptions) {
  const focusCalls: Array<FocusOptions | undefined> = [];
  const order = opts.order ?? 0;
  const el = {
    id: opts.id,
    order,
    tabIndex: opts.tabIndex ?? 0,
    focusCalls,
    matches(selector: string) {
      return selector === ':disabled' && Boolean(opts.disabled);
    },
    closest(selector: string) {
      if (selector.includes('[inert]') && (opts.inert || opts.ariaHidden)) {
        return {};
      }
      if (selector.includes('details:not([open])') && opts.collapsedDetailsChild) {
        return {};
      }
      return null;
    },
    getClientRects() {
      return opts.visible === false ? [] : [{}];
    },
    compareDocumentPosition(other: { order?: number }) {
      const otherOrder = other.order ?? 0;
      if (otherOrder > order) return 4; // DOCUMENT_POSITION_FOLLOWING
      if (otherOrder < order) return 2; // DOCUMENT_POSITION_PRECEDING
      return 0;
    },
    focus(options?: FocusOptions) {
      focusCalls.push(options);
    },
  };
  return el;
}

function makeFakeContainer(
  candidates: ReturnType<typeof makeFakeElement>[],
  contained: ReturnType<typeof makeFakeElement>[],
  rootState: { activeElement: unknown; isShadow?: boolean } = { activeElement: null },
) {
  const focusCalls: Array<FocusOptions | undefined> = [];
  const container = {
    focusCalls,
    querySelectorAll() {
      return candidates;
    },
    contains(node: unknown) {
      return node === container || contained.includes(node as ReturnType<typeof makeFakeElement>);
    },
    getRootNode() {
      return rootState.isShadow ? { activeElement: rootState.activeElement } : { activeElement: null };
    },
    ownerDocument: {
      get activeElement() {
        return rootState.isShadow ? null : rootState.activeElement;
      },
    },
    focus(options?: FocusOptions) {
      focusCalls.push(options);
    },
  };
  return container as unknown as HTMLElement & { focusCalls: Array<FocusOptions | undefined> };
}

test('tabbableControls excludes inert, aria-hidden, disabled, hidden, tabindex<0, and collapsed details descendants', () => {
  const closeBtn = makeFakeElement({ id: 'close', order: 1 });
  const summaryEl = makeFakeElement({ id: 'summary', order: 2 });
  const collapsedChild = makeFakeElement({ id: 'collapsed', order: 3, collapsedDetailsChild: true });
  const negativeTab = makeFakeElement({ id: 'stepper', order: 4, tabIndex: -1 });
  const disabledBtn = makeFakeElement({ id: 'disabled', order: 5, disabled: true });
  const inertBtn = makeFakeElement({ id: 'inert', order: 6, inert: true });
  const ariaHiddenBtn = makeFakeElement({ id: 'aria-hidden', order: 7, ariaHidden: true });
  const hiddenBtn = makeFakeElement({ id: 'hidden', order: 8, visible: false });
  const confirmBtn = makeFakeElement({ id: 'confirm', order: 9 });

  const all = [
    closeBtn,
    summaryEl,
    collapsedChild,
    negativeTab,
    disabledBtn,
    inertBtn,
    ariaHiddenBtn,
    hiddenBtn,
    confirmBtn,
  ];
  const container = makeFakeContainer(all, all);

  assert.deepEqual(
    tabbableControls(container).map(el => el.id),
    ['close', 'summary', 'confirm'],
  );
});

test('nextModalTabStop wraps only at boundaries and returns null for interior Tab navigation', () => {
  const first = makeFakeElement({ id: 'first', order: 1 });
  const datetimeInput = makeFakeElement({ id: 'datetime', order: 2 });
  const anchorMiddle = makeFakeElement({ id: 'anchor-middle', order: 3, tabIndex: -1 });
  const last = makeFakeElement({ id: 'last', order: 4 });
  const anchorEnd = makeFakeElement({ id: 'anchor-end', order: 5, tabIndex: -1 });
  const anchorStart = makeFakeElement({ id: 'anchor-start', order: 0, tabIndex: -1 });
  const outside = makeFakeElement({ id: 'outside', order: 99 });

  const container = makeFakeContainer(
    [anchorStart, first, datetimeInput, anchorMiddle, last, anchorEnd],
    [anchorStart, first, datetimeInput, anchorMiddle, last, anchorEnd],
  );

  // Empty container falls back to the container itself.
  const emptyContainer = makeFakeContainer([], []);
  assert.equal(nextModalTabStop(emptyContainer, null, false), emptyContainer);
  assert.equal(nextModalTabStop(emptyContainer, emptyContainer, true), emptyContainer);

  // Outside focus is redirected to first (Tab) or last (Shift+Tab).
  assert.equal(nextModalTabStop(container, outside as unknown as HTMLElement, false), first as unknown as HTMLElement);
  assert.equal(nextModalTabStop(container, outside as unknown as HTMLElement, true), last as unknown as HTMLElement);
  assert.equal(nextModalTabStop(container, null, false), first as unknown as HTMLElement);

  // Interior Tab / Shift+Tab passes through natively (returns null).
  assert.equal(nextModalTabStop(container, first as unknown as HTMLElement, false), null);
  assert.equal(nextModalTabStop(container, datetimeInput as unknown as HTMLElement, false), null);
  assert.equal(nextModalTabStop(container, datetimeInput as unknown as HTMLElement, true), null);
  assert.equal(nextModalTabStop(container, last as unknown as HTMLElement, true), null);

  // Boundary Tab / Shift+Tab wraps around.
  assert.equal(nextModalTabStop(container, last as unknown as HTMLElement, false), first as unknown as HTMLElement);
  assert.equal(nextModalTabStop(container, first as unknown as HTMLElement, true), last as unknown as HTMLElement);

  // Single-control container wraps onto itself in both directions.
  const soloContainer = makeFakeContainer([first], [first]);
  assert.equal(nextModalTabStop(soloContainer, first as unknown as HTMLElement, false), first as unknown as HTMLElement);
  assert.equal(nextModalTabStop(soloContainer, first as unknown as HTMLElement, true), first as unknown as HTMLElement);

  // In-container tabIndex=-1 element: passthrough when a neighbor exists, wrap when at edge.
  assert.equal(nextModalTabStop(container, anchorMiddle as unknown as HTMLElement, false), null);
  assert.equal(nextModalTabStop(container, anchorMiddle as unknown as HTMLElement, true), null);
  assert.equal(nextModalTabStop(container, anchorEnd as unknown as HTMLElement, false), first as unknown as HTMLElement);
  assert.equal(nextModalTabStop(container, anchorEnd as unknown as HTMLElement, true), null);
  assert.equal(nextModalTabStop(container, anchorStart as unknown as HTMLElement, true), last as unknown as HTMLElement);
  assert.equal(nextModalTabStop(container, anchorStart as unknown as HTMLElement, false), null);
});

test('trapModalTabKey prevents default only at boundaries in both Document and ShadowRoot contexts', () => {
  for (const isShadow of [false, true]) {
    const first = makeFakeElement({ id: 'first', order: 1 });
    const middle = makeFakeElement({ id: 'middle', order: 2 });
    const last = makeFakeElement({ id: 'last', order: 3 });
    const rootState: { activeElement: unknown; isShadow: boolean } = { activeElement: middle, isShadow };
    const container = makeFakeContainer([first, middle, last], [first, middle, last], rootState);

    let prevented = 0;
    const makeEvent = (key: string, shiftKey = false, extra: { ctrlKey?: boolean } = {}) => ({
      key,
      shiftKey,
      ...extra,
      preventDefault() {
        prevented += 1;
      },
    });

    // Interior Tab must not preventDefault or call focus.
    assert.equal(trapModalTabKey(container, makeEvent('Tab', false)), false);
    assert.equal(trapModalTabKey(container, makeEvent('Tab', true)), false);
    assert.equal(prevented, 0);
    assert.equal(first.focusCalls.length, 0);
    assert.equal(last.focusCalls.length, 0);

    // Non-Tab and modified Tab keys are ignored.
    rootState.activeElement = last;
    assert.equal(trapModalTabKey(container, makeEvent('Enter', false)), false);
    assert.equal(trapModalTabKey(container, makeEvent('Tab', false, { ctrlKey: true })), false);
    assert.equal(prevented, 0);

    // Forward Tab on last control prevents default and focuses first with preventScroll.
    assert.equal(trapModalTabKey(container, makeEvent('Tab', false)), true);
    assert.equal(prevented, 1);
    assert.deepEqual(first.focusCalls, [{ preventScroll: true }]);

    // Shift+Tab on first control prevents default and focuses last with preventScroll.
    rootState.activeElement = first;
    assert.equal(trapModalTabKey(container, makeEvent('Tab', true)), true);
    assert.equal(prevented, 2);
    assert.deepEqual(last.focusCalls, [{ preventScroll: true }]);

    // Empty container prevents default and focuses container with preventScroll.
    const emptyContainer = makeFakeContainer([], [], { activeElement: null, isShadow });
    assert.equal(trapModalTabKey(emptyContainer, makeEvent('Tab', false)), true);
    assert.equal(prevented, 3);
    assert.deepEqual(emptyContainer.focusCalls, [{ preventScroll: true }]);
  }
});
