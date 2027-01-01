import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  InlineConfirmPopover,
  shouldDismissInlinePopoverOnPointerDown,
} from './InlineConfirmPopover';
import { getMarketSourceActionAria } from './MarketSourcesPanel';
import { PluginInstallButton } from './PluginInstallButton';
import {
  focusIfLost,
  isEventPopoverDismiss,
  isTransientModalLayerTop,
  markEventAsPopoverDismiss,
  registerTransientModalLayer,
  resolveUsableFocusTarget,
} from './useModalKeyboardFocus';
import { trapModalTabKey } from '../lib/modalStack';

interface MockButton {
  id: string;
  order: number;
  tabIndex: number;
  disabled: boolean;
  isConnected: boolean;
  focusCalls: Array<FocusOptions | undefined>;
  ownerDocument: {
    body: unknown;
    documentElement: unknown;
    activeElement: unknown;
  };
  getRootNode: () => unknown;
  matches: (selector: string) => boolean;
  closest: (selector: string) => null;
  getClientRects: () => Array<{ width: number }>;
  compareDocumentPosition: (other: MockButton) => number;
  focus: (options?: FocusOptions) => void;
}

function makeFakeButton(
  id: string,
  order: number,
  doc: { body: unknown; documentElement: unknown; activeElement: unknown },
  opts: {
    disabled?: boolean;
    connected?: boolean;
    tabIndex?: number;
    shadowRoot?: { activeElement: unknown };
  } = {},
): MockButton {
  const focusCalls: Array<FocusOptions | undefined> = [];
  const btn: MockButton = {
    id,
    order,
    tabIndex: opts.tabIndex ?? 0,
    disabled: Boolean(opts.disabled),
    isConnected: opts.connected ?? true,
    focusCalls,
    ownerDocument: doc,
    getRootNode() {
      return opts.shadowRoot ?? doc;
    },
    matches(selector: string) {
      return selector === ':disabled' && this.disabled;
    },
    closest() {
      return null;
    },
    getClientRects() {
      return [{ width: 64 }];
    },
    compareDocumentPosition(other: MockButton) {
      if (other.order > this.order) return 4;
      if (other.order < this.order) return 2;
      return 0;
    },
    focus(options?: FocusOptions) {
      focusCalls.push(options);
      if (opts.shadowRoot) {
        opts.shadowRoot.activeElement = btn;
      } else {
        doc.activeElement = btn;
      }
    },
  };
  return btn;
}

function makeFakeDialogContainer(
  controls: MockButton[],
  doc: { body: unknown; documentElement: unknown; activeElement: unknown },
  shadowRoot?: { activeElement: unknown },
) {
  const container = {
    tabIndex: -1,
    isConnected: true,
    ownerDocument: doc,
    getRootNode() {
      return shadowRoot ?? doc;
    },
    querySelectorAll() {
      return controls.filter((c) => c.isConnected);
    },
    contains(node: unknown) {
      return node === container || controls.includes(node as MockButton);
    },
    focus() {
      if (shadowRoot) {
        shadowRoot.activeElement = container;
      } else {
        doc.activeElement = container;
      }
    },
  };
  return container as unknown as HTMLElement;
}

test('nested ModalStackHost layer yields Escape and Tab to InlineConfirmPopover until popover closes', () => {
  const body = { tagName: 'BODY' };
  const docEl = { tagName: 'HTML' };
  const doc = { body, documentElement: docEl, activeElement: body as unknown };

  const unregisterModal = registerTransientModalLayer('modal-stack:upload');
  try {
    assert.equal(isTransientModalLayerTop('modal-stack:upload'), true);

    const unregisterPopover = registerTransientModalLayer('market-source-confirm-s1');
    let parentPopped = 0;
    let popoverDismissed = 0;

    // Simulate ModalStackHost and InlineConfirmPopover Escape handlers
    const handleModalEscape = () => {
      if (!isTransientModalLayerTop('modal-stack:upload')) return false;
      parentPopped += 1;
      return true;
    };
    const handlePopoverEscape = () => {
      if (!isTransientModalLayerTop('market-source-confirm-s1')) return false;
      popoverDismissed += 1;
      unregisterPopover();
      return true;
    };

    // While popover is open, ModalStackHost yields both Escape and Tab
    assert.equal(isTransientModalLayerTop('modal-stack:upload'), false);
    assert.equal(isTransientModalLayerTop('market-source-confirm-s1'), true);

    // Tab wraps within the popover's two buttons (Cancel <-> Confirm)
    const cancelBtn = makeFakeButton('popover-cancel', 0, doc);
    const confirmBtn = makeFakeButton('popover-confirm', 1, doc);
    const popoverContainer = makeFakeDialogContainer([cancelBtn, confirmBtn], doc);

    doc.activeElement = confirmBtn;
    let prevented = 0;
    assert.equal(
      trapModalTabKey(popoverContainer, {
        key: 'Tab',
        shiftKey: false,
        preventDefault: () => { prevented += 1; },
      }),
      true,
    );
    assert.equal(prevented, 1);
    assert.equal(doc.activeElement, cancelBtn);

    // Shift+Tab on first button wraps back to confirmBtn
    assert.equal(
      trapModalTabKey(popoverContainer, {
        key: 'Tab',
        shiftKey: true,
        preventDefault: () => { prevented += 1; },
      }),
      true,
    );
    assert.equal(prevented, 2);
    assert.equal(doc.activeElement, confirmBtn);

    // First Escape closes only the popover, not CustomInstallDialog
    assert.equal(handleModalEscape(), false);
    assert.equal(handlePopoverEscape(), true);
    assert.equal(popoverDismissed, 1);
    assert.equal(parentPopped, 0);

    // After popover closes, ModalStackHost regains top layer for the next Escape
    assert.equal(isTransientModalLayerTop('modal-stack:upload'), true);
    assert.equal(handleModalEscape(), true);
    assert.equal(parentPopped, 1);
  } finally {
    unregisterModal();
  }
});

test('resolveUsableFocusTarget and focusIfLost skip disabled or disconnected triggers and fall back cleanly', () => {
  const body = { tagName: 'BODY' };
  const docEl = { tagName: 'HTML' };
  const doc = { body, documentElement: docEl, activeElement: body as unknown };

  const disabledTrigger = makeFakeButton('install-trigger', 0, doc, { disabled: true });
  const disconnectedTrigger = makeFakeButton('removed-source-btn', 1, doc, { connected: false });
  const headingFallback = makeFakeButton('hg-custom-sources-title', 2, doc, { tabIndex: -1 });

  // Disabled trigger is skipped by both resolveUsableFocusTarget and focusIfLost
  assert.equal(
    resolveUsableFocusTarget(disabledTrigger as unknown as HTMLElement),
    null,
  );
  focusIfLost(disabledTrigger as unknown as HTMLElement);
  assert.equal(disabledTrigger.focusCalls.length, 0);
  assert.equal(doc.activeElement, body);

  // Once cancelling clears and trigger is re-enabled, focusIfLost restores focus to it
  disabledTrigger.disabled = false;
  assert.equal(
    resolveUsableFocusTarget(disabledTrigger as unknown as HTMLElement),
    disabledTrigger as unknown as HTMLElement,
  );
  focusIfLost(disabledTrigger as unknown as HTMLElement);
  assert.equal(disabledTrigger.focusCalls.length, 1);
  assert.deepEqual(disabledTrigger.focusCalls[0], { preventScroll: true });
  assert.equal(doc.activeElement, disabledTrigger);

  // Disconnected trigger falls back to heading (tabIndex=-1) when focus drops to body
  doc.activeElement = body;
  const resolved = resolveUsableFocusTarget(
    disconnectedTrigger as unknown as HTMLElement,
    headingFallback as unknown as HTMLElement,
  );
  assert.equal(resolved, headingFallback as unknown as HTMLElement);
  focusIfLost(resolved);
  assert.equal(headingFallback.focusCalls.length, 1);
  assert.equal(doc.activeElement, headingFallback);
});

test('shouldDismissInlinePopoverOnPointerDown uses composedPath for ShadowRoot safety and respects disabled/top-layer guards', () => {
  const dialogEl = {
    contains: () => false,
  } as unknown as HTMLElement;
  const triggerEl = {
    contains: () => false,
  } as unknown as HTMLElement;
  const shadowInnerEl = {} as EventTarget;
  const outsideEl = {} as EventTarget;

  // Click inside popover via composedPath (ShadowRoot) -> do not dismiss
  assert.equal(
    shouldDismissInlinePopoverOnPointerDown(
      { target: outsideEl, composedPath: () => [shadowInnerEl, dialogEl] },
      dialogEl,
      triggerEl,
      { disabled: false, isTopLayer: true },
    ),
    false,
  );

  // Click on trigger via composedPath -> do not dismiss
  assert.equal(
    shouldDismissInlinePopoverOnPointerDown(
      { target: outsideEl, composedPath: () => [triggerEl] },
      dialogEl,
      triggerEl,
      { disabled: false, isTopLayer: true },
    ),
    false,
  );

  // Click outside both dialog and trigger -> dismiss
  assert.equal(
    shouldDismissInlinePopoverOnPointerDown(
      { target: outsideEl, composedPath: () => [outsideEl] },
      dialogEl,
      triggerEl,
      { disabled: false, isTopLayer: true },
    ),
    true,
  );

  // Async action in flight (disabled) -> ignore outside click
  assert.equal(
    shouldDismissInlinePopoverOnPointerDown(
      { target: outsideEl, composedPath: () => [outsideEl] },
      dialogEl,
      triggerEl,
      { disabled: true, isTopLayer: true },
    ),
    false,
  );

  // Covered by another layer (not top) -> ignore outside click
  assert.equal(
    shouldDismissInlinePopoverOnPointerDown(
      { target: outsideEl, composedPath: () => [outsideEl] },
      dialogEl,
      triggerEl,
      { disabled: false, isTopLayer: false },
    ),
    false,
  );
});

test('InlineConfirmPopover and PluginInstallButton render dialog ARIA attributes and data-autofocus', () => {
  const closedMarkup = renderToStaticMarkup(
    React.createElement(InlineConfirmPopover, {
      isOpen: false,
      layerId: 'test-popover',
      ariaLabel: '确认操作',
      onDismiss: () => {},
      children: React.createElement('button', { type: 'button' }, '取消'),
    }),
  );
  assert.equal(closedMarkup, '');

  const openMarkup = renderToStaticMarkup(
    React.createElement(InlineConfirmPopover, {
      isOpen: true,
      layerId: 'test-popover',
      ariaLabel: '停用「测试源」',
      className: 'hg-source-confirm',
      onDismiss: () => {},
      children: ({ dismiss }) =>
        React.createElement(
          'button',
          { type: 'button', 'data-autofocus': 'true', onClick: dismiss },
          '取消',
        ),
    }),
  );
  assert.match(openMarkup, /class="hg-install-confirm hg-source-confirm"/);
  assert.match(openMarkup, /role="dialog"/);
  assert.match(openMarkup, /aria-label="停用「测试源」"/);
  assert.match(openMarkup, /tabindex="-1"/i);
  assert.match(openMarkup, /data-autofocus="true"/);

  const downloadingBtnMarkup = renderToStaticMarkup(
    React.createElement(PluginInstallButton, {
      pluginName: 'Docker 控制台',
      label: '安装',
      icon: 'download-install',
      busy: true,
      locked: false,
      operation: {
        operationId: 'op-1',
        kind: 'plugin.install',
        target: 'dockerctl',
        resourceKey: 'plugin:dockerctl',
        title: '安装 Docker 控制台',
        operationStatus: 'running',
        stage: 'downloading',
        progressMode: 'determinate',
        percent: 42,
        detail: '正在下载',
        startedAtMs: 1000,
        updatedAtMs: 2000,
        finishedAtMs: null,
        errorCode: null,
        error: null,
      },
      onInstall: () => {},
      onCancel: async () => {},
    }),
  );
  assert.match(downloadingBtnMarkup, /aria-haspopup="dialog"/);
  assert.match(downloadingBtnMarkup, /aria-expanded="false"/);
});

test('markEventAsPopoverDismiss prevents arming backdrop on pointerdown and defers close until click while clearing on new press or pointercancel', () => {
  const unregisterModal = registerTransientModalLayer('modal-stack:upload');
  try {
    const unregisterPopover = registerTransientModalLayer('market-source-confirm-s1');
    let armedEntryId: string | null = null;
    let popCount = 0;

    const handleBackdropPointerDownCapture = () => {
      armedEntryId = null;
    };
    const handleBackdropPointerDown = (
      entryId: string,
      nativeEvent: Event,
      startedOnBackdrop: boolean,
    ) => {
      if (
        startedOnBackdrop &&
        !isEventPopoverDismiss(nativeEvent) &&
        isTransientModalLayerTop(`modal-stack:${entryId}`)
      ) {
        armedEntryId = entryId;
      }
    };
    const handleBackdropPointerCancel = () => {
      armedEntryId = null;
    };
    const handleBackdropClick = (entryId: string, clickedOnBackdrop: boolean) => {
      const wasArmed = armedEntryId === entryId;
      armedEntryId = null;
      if (
        wasArmed &&
        clickedOnBackdrop &&
        isTransientModalLayerTop(`modal-stack:${entryId}`)
      ) {
        popCount += 1;
      }
    };

    // Gesture 1 (popover open): capture-phase pointerdown marks nativeEvent and unmounts popover
    const firstGestureEvent = new Event('pointerdown');
    markEventAsPopoverDismiss(firstGestureEvent);
    unregisterPopover();
    handleBackdropPointerDownCapture();
    handleBackdropPointerDown('upload', firstGestureEvent, true);
    assert.equal(armedEntryId, null);
    // Subsequent click from the same gesture does NOT close the outer modal
    handleBackdropClick('upload', true);
    assert.equal(popCount, 0);

    // Gesture 2 (pointercancel): arming on pointerdown is cleared by pointercancel
    const cancelledEvent = new Event('pointerdown');
    handleBackdropPointerDownCapture();
    handleBackdropPointerDown('upload', cancelledEvent, true);
    assert.equal(armedEntryId, 'upload');
    handleBackdropPointerCancel();
    assert.equal(armedEntryId, null);
    handleBackdropClick('upload', true);
    assert.equal(popCount, 0);

    // Gesture 3 (stale arm cleared by a new pointerdown inside dialog): does not close on click
    const staleArmEvent = new Event('pointerdown');
    handleBackdropPointerDownCapture();
    handleBackdropPointerDown('upload', staleArmEvent, true);
    assert.equal(armedEntryId, 'upload');
    const dialogPressEvent = new Event('pointerdown');
    handleBackdropPointerDownCapture();
    handleBackdropPointerDown('upload', dialogPressEvent, false);
    assert.equal(armedEntryId, null);
    handleBackdropClick('upload', true);
    assert.equal(popCount, 0);

    // Gesture 4 (popover closed): pointerdown arms backdrop without unmounting yet; click closes outer modal
    const secondGestureEvent = new Event('pointerdown');
    assert.equal(isEventPopoverDismiss(secondGestureEvent), false);
    handleBackdropPointerDownCapture();
    handleBackdropPointerDown('upload', secondGestureEvent, true);
    assert.equal(armedEntryId, 'upload');
    assert.equal(popCount, 0);
    handleBackdropClick('upload', true);
    assert.equal(armedEntryId, null);
    assert.equal(popCount, 1);

    // Null/undefined guard
    assert.equal(isEventPopoverDismiss(null), false);
    assert.equal(isEventPopoverDismiss(undefined), false);
  } finally {
    unregisterModal();
  }
});

test('getMarketSourceActionAria matches actual dialog vs direct/inline branches by developerEnabled', () => {
  // Developer mode OFF: enabled source "停用" and "移除" both open InlineConfirmPopover dialog
  assert.deepEqual(
    getMarketSourceActionAria({
      sourceId: 'community',
      sourceEnabled: true,
      developerEnabled: false,
      confirmation: null,
      removeId: '',
    }),
    {
      toggleHasPopup: 'dialog',
      toggleExpanded: false,
      removeHasPopup: 'dialog',
      removeExpanded: false,
    },
  );
  assert.deepEqual(
    getMarketSourceActionAria({
      sourceId: 'community',
      sourceEnabled: true,
      developerEnabled: false,
      confirmation: { id: 'community', action: 'disable' },
      removeId: '',
    }),
    {
      toggleHasPopup: 'dialog',
      toggleExpanded: true,
      removeHasPopup: 'dialog',
      removeExpanded: false,
    },
  );
  assert.deepEqual(
    getMarketSourceActionAria({
      sourceId: 'community',
      sourceEnabled: false,
      developerEnabled: false,
      confirmation: { id: 'community', action: 'remove' },
      removeId: '',
    }),
    {
      toggleHasPopup: undefined,
      toggleExpanded: undefined,
      removeHasPopup: 'dialog',
      removeExpanded: true,
    },
  );

  // Developer mode ON: "停用" is direct execution (no dialog ARIA), "移除" expands inline removeId (no dialog ARIA)
  assert.deepEqual(
    getMarketSourceActionAria({
      sourceId: 'community',
      sourceEnabled: true,
      developerEnabled: true,
      confirmation: null,
      removeId: '',
    }),
    {
      toggleHasPopup: undefined,
      toggleExpanded: undefined,
      removeHasPopup: undefined,
      removeExpanded: false,
    },
  );
  assert.deepEqual(
    getMarketSourceActionAria({
      sourceId: 'community',
      sourceEnabled: true,
      developerEnabled: true,
      confirmation: null,
      removeId: 'community',
    }),
    {
      toggleHasPopup: undefined,
      toggleExpanded: undefined,
      removeHasPopup: undefined,
      removeExpanded: true,
    },
  );
});
