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
