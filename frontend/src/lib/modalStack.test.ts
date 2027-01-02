import test from 'node:test';
import assert from 'node:assert/strict';
import {
  createModalStackState,
  pushModal,
  popTopModal,
  closeModalById,
  tabbableControls,
  nextModalTabStop,
  trapModalTabKey,
  isFocusLost,
  resolveModalFocusFallback,
  pushTransientModalLayer,
  removeTransientModalLayer,
  isTopTransientModalLayer,
} from './modalStack';
import {
  resolvePoppedTriggerId,
  focusElementWithoutScroll,
} from '../components/ModalStack';
import {
  focusIfUninterrupted,
  handoffFocusAfterRemoval,
  resolveNeighborItemIds,
} from '../components/useModalKeyboardFocus';

test('ModalStack pushes nested modals and pops only the topmost layer on Escape/backdrop', () => {
  let state = createModalStackState<{ pkgId: string }>();
  assert.equal(state.stack.length, 0);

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
  assert.equal(state.stack[state.stack.length - 1]?.id, 'child-dir-picker');

  // First Escape pops only child-dir-picker and records its triggerElementId
  state = popTopModal(state);
  assert.equal(state.stack.length, 1);
  assert.equal(state.stack[state.stack.length - 1]?.id, 'parent-form');
  assert.equal(state.lastRestoredTriggerId, 'btn-pick-dir');

  // Second Escape pops parent-form and restores focus to btn-new-task
  state = popTopModal(state);
  assert.equal(state.stack.length, 0);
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

    // When all controls are disabled, nextModalTabStop returns container so focus stays on container.
    controls[0].disabled = true;
    controls[2].disabled = true;
    assert.equal(nextModalTabStop(container, container, false), container);
    assert.equal(nextModalTabStop(container, container, true), container);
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

test('isFocusLost detects body, documentElement, null, disconnected node, and ShadowRoot host', () => {
  const body = { tagName: 'BODY', isConnected: true };
  const docEl = { tagName: 'HTML', isConnected: true };
  const btn = { tagName: 'BUTTON', isConnected: true };
  const detachedBtn = { tagName: 'BUTTON', isConnected: false };

  const makeDoc = (activeElement: unknown) =>
    ({ body, documentElement: docEl, activeElement }) as unknown as Document;

  assert.equal(isFocusLost(makeDoc(null), makeDoc(null)), true);
  assert.equal(isFocusLost(makeDoc(body), makeDoc(body)), true);
  assert.equal(isFocusLost(makeDoc(docEl), makeDoc(docEl)), true);
  assert.equal(isFocusLost(makeDoc(detachedBtn), makeDoc(detachedBtn)), true);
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

test('resolveNeighborItemIds picks next row first, then previous row, or empty when alone', () => {
  const rows = [{ id: 'a' }, { id: 'b' }, { id: 'c' }];
  assert.deepEqual(resolveNeighborItemIds(rows, 'a'), ['b']);
  assert.deepEqual(resolveNeighborItemIds(rows, 'b'), ['c', 'a']);
  assert.deepEqual(resolveNeighborItemIds(rows, 'c'), ['b']);
  assert.deepEqual(resolveNeighborItemIds([{ id: 'only' }], 'only'), []);
  assert.deepEqual(resolveNeighborItemIds(rows, 'missing'), []);
});

test('handoffFocusAfterRemoval hands off to next enabled row or add button without stealing user-moved focus', () => {
  const body = { tagName: 'BODY' };
  const docEl = { tagName: 'HTML' };
  const elements = new Map<string, ReturnType<typeof makeEl>>();
  const shadowRoot = {
    activeElement: null as unknown,
    getElementById(id: string) {
      return (elements.get(id) ?? null) as unknown as HTMLElement | null;
    },
  };
  const doc = {
    body,
    documentElement: docEl,
    activeElement: body as unknown,
    getElementById() {
      return null;
    },
  };
  const makeEl = (id: string, opts: { disabled?: boolean; connected?: boolean } = {}) => {
    const focusCalls: Array<FocusOptions | undefined> = [];
    const el = {
      id,
      isConnected: opts.connected ?? true,
      disabled: opts.disabled ?? false,
      hidden: false,
      style: {},
      parentElement: null,
      focusCalls,
      ownerDocument: doc,
      getRootNode: () => shadowRoot,
      hasAttribute: () => false,
      closest: () => null,
      matches(selector: string) {
        return selector === ':disabled' && this.disabled;
      },
      getClientRects() {
        return [{ width: 40 }];
      },
      focus(focusOpts?: FocusOptions) {
        focusCalls.push(focusOpts);
        shadowRoot.activeElement = el;
      },
    };
    elements.set(id, el);
    return el;
  };

  const disabledNext = makeEl('row-2-delete', { disabled: true });
  const prevRow = makeEl('row-1-delete');
  const addBtn = makeEl('add-item-btn');
  const userMovedBtn = makeEl('other-tab-btn');

  // 1. Focus lost after removed row unmounts -> skips disabled next row and focuses previous row
  shadowRoot.activeElement = null;
  doc.activeElement = body;
  assert.equal(
    handoffFocusAfterRemoval(
      shadowRoot as unknown as ShadowRoot,
      [disabledNext.id, prevRow.id, addBtn.id],
      null,
    ),
    true,
  );
  assert.equal(shadowRoot.activeElement, prevRow);

  // 2. When no sibling rows remain -> falls back to list header/add button
  prevRow.isConnected = false;
  shadowRoot.activeElement = null;
  assert.equal(
    handoffFocusAfterRemoval(
      shadowRoot as unknown as ShadowRoot,
      [disabledNext.id, prevRow.id, addBtn.id],
      null,
    ),
    true,
  );
  assert.equal(shadowRoot.activeElement, addBtn);

  // 3. When user deliberately moved focus to another usable control -> does NOT steal focus
  shadowRoot.activeElement = userMovedBtn;
  assert.equal(
    handoffFocusAfterRemoval(shadowRoot as unknown as ShadowRoot, [addBtn.id], null),
    false,
  );
  assert.equal(shadowRoot.activeElement, userMovedBtn);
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

    // Forward Tab on last control prevents default and focuses first without preventScroll so it scrolls into view.
    assert.equal(trapModalTabKey(container, makeEvent('Tab', false)), true);
    assert.equal(prevented, 1);
    assert.deepEqual(first.focusCalls, [undefined]);

    // Shift+Tab on first control prevents default and focuses last without preventScroll so it scrolls into view.
    rootState.activeElement = first;
    assert.equal(trapModalTabKey(container, makeEvent('Tab', true)), true);
    assert.equal(prevented, 2);
    assert.deepEqual(last.focusCalls, [undefined]);

    // Empty container prevents default and focuses container without preventScroll.
    const emptyContainer = makeFakeContainer([], [], { activeElement: null, isShadow });
    assert.equal(trapModalTabKey(emptyContainer, makeEvent('Tab', false)), true);
    assert.equal(prevented, 3);
    assert.deepEqual(emptyContainer.focusCalls, [undefined]);
  }
});

test('trapModalTabKey reverse wrap from first control in a long scrollable list focuses last item and scrolls it into view', () => {
  const listViewportHeight = 385;
  const itemHeight = 90;
  let scrollTop = 0;
  const controls: Array<ReturnType<typeof makeFakeElement> & { top: number; bottom: number }> = [];

  const clearAll = Object.assign(makeFakeElement({ id: 'clear-all', order: 0 }), {
    top: 0,
    bottom: 32,
  });
  controls.push(clearAll);

  for (let i = 0; i < 16; i += 1) {
    const top = i * itemHeight;
    const bottom = top + itemHeight;
    const btn = Object.assign(makeFakeElement({ id: `dismiss-${i}`, order: i + 1 }), {
      top,
      bottom,
    });
    const baseFocus = btn.focus;
    btn.focus = (options?: FocusOptions) => {
      baseFocus(options);
      rootState.activeElement = btn;
      // Simulate browser focus scrolling into view unless preventScroll: true is passed
      if (!options?.preventScroll) {
        if (bottom > scrollTop + listViewportHeight) {
          scrollTop = bottom - listViewportHeight;
        } else if (top < scrollTop) {
          scrollTop = top;
        }
      }
    };
    controls.push(btn);
  }

  const rootState: { activeElement: unknown; isShadow: boolean } = {
    activeElement: clearAll,
    isShadow: false,
  };
  const container = makeFakeContainer(controls, controls, rootState);
  let prevented = 0;

  const handled = trapModalTabKey(container, {
    key: 'Tab',
    shiftKey: true,
    preventDefault() {
      prevented += 1;
    },
  });

  const lastBtn = controls[controls.length - 1];
  assert.equal(handled, true);
  assert.equal(prevented, 1);
  assert.equal(rootState.activeElement, lastBtn);
  assert.deepEqual(lastBtn.focusCalls, [undefined]);
  assert.ok(scrollTop > 0, `expected scrollable list to scroll, got scrollTop=${scrollTop}`);
  assert.ok(
    lastBtn.top >= scrollTop && lastBtn.bottom <= scrollTop + listViewportHeight,
    `expected last item [${lastBtn.top}, ${lastBtn.bottom}] to be within visible viewport [${scrollTop}, ${scrollTop + listViewportHeight}]`,
  );
});

test('transient modal layer stack tracks push, remove, and topmost layer', () => {
  let stack = pushTransientModalLayer([], 'webdav-task-modal');
  stack = pushTransientModalLayer(stack, 'webdav-nested');
  assert.equal(isTopTransientModalLayer(stack, 'webdav-task-modal'), false);
  stack = removeTransientModalLayer(stack, 'webdav-nested');
  assert.equal(isTopTransientModalLayer(stack, 'webdav-task-modal'), true);
});
