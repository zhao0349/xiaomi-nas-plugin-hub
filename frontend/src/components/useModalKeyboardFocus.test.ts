import assert from 'node:assert/strict';
import test from 'node:test';
import React, { useRef } from 'react';
import { flushSync } from 'react-dom';
import { createRoot } from 'react-dom/client';
import { registerTransientModalLayer, useModalKeyboardFocus } from './useModalKeyboardFocus';

interface MiniDocument {
  nodeType: number;
  documentElement: MiniNode;
  body: MiniNode;
  activeElement: MiniNode | null;
  defaultView: Record<string, unknown>;
  createElement: (tag: string) => MiniNode;
  createElementNS: (_ns: string, tag: string) => MiniNode;
  createTextNode: (text: string) => MiniNode;
  createComment: (text: string) => MiniNode;
  getElementById: (id: string) => MiniNode | null;
  addEventListener: () => void;
  removeEventListener: () => void;
}

class MiniNode {
  nodeType: number;
  nodeName: string;
  tagName: string;
  nodeValue = '';
  parentNode: MiniNode | null = null;
  childNodes: MiniNode[] = [];
  ownerDocument: MiniDocument;
  attributes: Record<string, string> = {};
  dataset: Record<string, string> = {};
  listeners: Record<string, Array<(event: unknown) => void>> = {};
  style: Record<string, string> = {};
  id = '';
  type = '';
  disabled = false;
  tabIndex = 0;
  className = '';
  focusCount = 0;

  constructor(nodeType: number, name: string, ownerDocument: MiniDocument) {
    this.nodeType = nodeType;
    this.nodeName = name;
    this.tagName = name;
    this.ownerDocument = ownerDocument;
  }

  get isConnected(): boolean {
    if (this === this.ownerDocument.documentElement) {
      return true;
    }
    let cur = this.parentNode;
    while (cur) {
      if (cur === this.ownerDocument.documentElement) {
        return true;
      }
      cur = cur.parentNode;
    }
    return false;
  }

  get firstChild(): MiniNode | null {
    return this.childNodes[0] ?? null;
  }

  get lastChild(): MiniNode | null {
    return this.childNodes[this.childNodes.length - 1] ?? null;
  }

  get nextSibling(): MiniNode | null {
    if (!this.parentNode) return null;
    const idx = this.parentNode.childNodes.indexOf(this);
    return idx >= 0 ? (this.parentNode.childNodes[idx + 1] ?? null) : null;
  }

  get children(): MiniNode[] {
    return this.childNodes.filter((node) => node.nodeType === 1);
  }

  set textContent(value: string) {
    if (!value) {
      this.childNodes = [];
      return;
    }
    const textNode = new MiniNode(3, '#text', this.ownerDocument);
    textNode.nodeValue = value;
    textNode.parentNode = this;
    this.childNodes = [textNode];
  }

  appendChild(child: MiniNode): MiniNode {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.childNodes.push(child);
    return child;
  }

  insertBefore(child: MiniNode, refNode: MiniNode | null): MiniNode {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    const idx = refNode ? this.childNodes.indexOf(refNode) : -1;
    if (idx < 0) {
      this.childNodes.push(child);
    } else {
      this.childNodes.splice(idx, 0, child);
    }
    return child;
  }

  removeChild(child: MiniNode): MiniNode {
    const idx = this.childNodes.indexOf(child);
    if (idx >= 0) this.childNodes.splice(idx, 1);
    child.parentNode = null;
    if (this.ownerDocument.activeElement && !this.ownerDocument.activeElement.isConnected) {
      this.ownerDocument.activeElement = this.ownerDocument.body;
    }
    return child;
  }

  contains(target: unknown): boolean {
    let cur = target as MiniNode | null;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode ?? null;
    }
    return false;
  }

  getRootNode(): MiniDocument {
    return this.ownerDocument;
  }

  querySelectorAll(): MiniNode[] {
    const found: MiniNode[] = [];
    const walk = (node: MiniNode) => {
      for (const child of node.childNodes) {
        if (child.nodeType === 1 && child.tagName === 'BUTTON') {
          found.push(child);
        }
        walk(child);
      }
    };
    walk(this);
    return found;
  }

  matches(selector: string): boolean {
    return selector === ':disabled' && this.disabled;
  }

  closest(): MiniNode | null {
    return null;
  }

  getClientRects(): Array<{ width: number }> {
    return [{ width: 40 }];
  }

  compareDocumentPosition(): number {
    return 0;
  }

  setAttribute(name: string, value: string): void {
    this.attributes[name] = String(value);
    if (name === 'id') this.id = String(value);
    if (name === 'class') this.className = String(value);
    if (name.startsWith('data-')) {
      const key = name.slice(5).replace(/-([a-z])/g, (_, ch: string) => ch.toUpperCase());
      this.dataset[key] = String(value);
    }
  }

  removeAttribute(name: string): void {
    delete this.attributes[name];
    if (name === 'id') this.id = '';
  }

  getAttribute(name: string): string | null {
    return this.attributes[name] ?? null;
  }

  hasAttribute(name: string): boolean {
    return name in this.attributes;
  }

  addEventListener(type: string, listener: (event: unknown) => void): void {
    (this.listeners[type] ??= []).push(listener);
  }

  removeEventListener(type: string, listener: (event: unknown) => void): void {
    const list = this.listeners[type];
    if (list) this.listeners[type] = list.filter((fn) => fn !== listener);
  }

  focus(): void {
    if (!this.isConnected) {
      return;
    }
    this.focusCount += 1;
    this.ownerDocument.activeElement = this;
  }
}

interface MiniEnv {
  doc: MiniDocument;
  flushRaf: () => void;
}

async function withMiniDom<T>(run: (env: MiniEnv) => T | Promise<T>): Promise<T> {
  const g = globalThis as Record<string, unknown>;
  const saved = {
    window: g.window,
    document: g.document,
    HTMLElement: g.HTMLElement,
    Element: g.Element,
    Node: g.Node,
  };

  let nextRafId = 1;
  const rafQueue = new Map<number, FrameRequestCallback>();

  const findById = (node: MiniNode, id: string): MiniNode | null => {
    if (node.id === id) return node;
    for (const child of node.childNodes) {
      const match = findById(child, id);
      if (match) return match;
    }
    return null;
  };

  const doc: MiniDocument = {
    nodeType: 9,
    documentElement: null as unknown as MiniNode,
    body: null as unknown as MiniNode,
    activeElement: null,
    defaultView: {},
    createElement(tag: string) {
      return new MiniNode(1, tag.toUpperCase(), doc);
    },
    createElementNS(_ns: string, tag: string) {
      return new MiniNode(1, tag.toUpperCase(), doc);
    },
    createTextNode(text: string) {
      const node = new MiniNode(3, '#text', doc);
      node.nodeValue = text;
      return node;
    },
    createComment(text: string) {
      const node = new MiniNode(8, '#comment', doc);
      node.nodeValue = text;
      return node;
    },
    getElementById(id: string) {
      return findById(doc.documentElement, id);
    },
    addEventListener() {},
    removeEventListener() {},
  };
  doc.documentElement = doc.createElement('html');
  doc.body = doc.createElement('body');
  doc.documentElement.appendChild(doc.body);
  doc.activeElement = doc.body;

  const win = {
    document: doc,
    addEventListener() {},
    removeEventListener() {},
    requestAnimationFrame(cb: FrameRequestCallback) {
      const id = nextRafId++;
      rafQueue.set(id, cb);
      return id;
    },
    cancelAnimationFrame(id: number) {
      rafQueue.delete(id);
    },
    HTMLInputElement: MiniNode,
    HTMLIFrameElement: class {},
  };
  doc.defaultView = win;

  const flushRaf = () => {
    const entries = [...rafQueue.entries()];
    rafQueue.clear();
    for (const [, cb] of entries) {
      cb(0);
    }
  };

  g.window = win;
  g.document = doc;
  g.HTMLElement = MiniNode;
  g.Element = MiniNode;
  g.Node = MiniNode;
  try {
    const result = await run({ doc, flushRaf });
    await new Promise((resolve) => setImmediate(resolve));
    await new Promise((resolve) => setImmediate(resolve));
    return result;
  } finally {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) {
        delete g[key];
      } else {
        g[key] = value;
      }
    }
  }
}

interface ResponsivePickerHarnessProps {
  layerId: string;
  isMobile: boolean;
  isOpen: boolean;
  onTriggerRef?: (el: HTMLButtonElement | null) => void;
}

function ResponsivePickerHarness({
  layerId,
  isMobile,
  isOpen,
  onTriggerRef,
}: ResponsivePickerHarnessProps) {
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const dialogRef = useRef<HTMLDivElement | null>(null);

  useModalKeyboardFocus({
    layerId,
    isOpen,
    dialogRef,
    triggerRef,
    onCancel: () => {},
  });

  const attachTrigger = (node: HTMLButtonElement | null) => {
    triggerRef.current = node;
    onTriggerRef?.(node);
  };

  return React.createElement(
    'div',
    null,
    isMobile
      ? React.createElement(
          'button',
          {
            key: 'mobile-trigger',
            id: `${layerId}-mobile-trigger`,
            type: 'button',
            ref: attachTrigger,
          },
          'Mobile Trigger',
        )
      : React.createElement(
          'div',
          { key: 'desktop-wrapper' },
          React.createElement(
            'button',
            {
              id: `${layerId}-desktop-trigger`,
              type: 'button',
              ref: attachTrigger,
            },
            'Desktop Trigger',
          ),
        ),
    isOpen
      ? React.createElement(
          'div',
          {
            ref: dialogRef,
            role: 'dialog',
            tabIndex: -1,
          },
          React.createElement('button', { type: 'button', id: `${layerId}-confirm` }, '确定'),
        )
      : null,
  );
}

test('useModalKeyboardFocus restores focus to the remounted logical trigger across desktop <-> mobile layout switches', async () => {
  await withMiniDom(({ doc, flushRaf }) => {
    const container = doc.createElement('div');
    doc.body.appendChild(container);
    const root = createRoot(container as unknown as Element);

    const triggerBox: { current: MiniNode | null } = { current: null };
    const captureTrigger = (el: HTMLButtonElement | null) => {
      if (el) {
        triggerBox.current = el as unknown as MiniNode;
      }
    };

    // 1. Desktop -> Mobile: open on desktop, then switch to mobile while closing
    flushSync(() => {
      root.render(
        React.createElement(ResponsivePickerHarness, {
          layerId: 'time-picker-d2m',
          isMobile: false,
          isOpen: true,
          onTriggerRef: captureTrigger,
        }),
      );
    });
    const desktopTrigger = triggerBox.current;
    assert.ok(desktopTrigger);
    assert.equal(desktopTrigger.id, 'time-picker-d2m-desktop-trigger');
    flushRaf();
    assert.equal(doc.activeElement?.id, 'time-picker-d2m-confirm');

    flushSync(() => {
      root.render(
        React.createElement(ResponsivePickerHarness, {
          layerId: 'time-picker-d2m',
          isMobile: true,
          isOpen: false,
          onTriggerRef: captureTrigger,
        }),
      );
    });
    const mobileTrigger = triggerBox.current;
    assert.ok(mobileTrigger);
    assert.equal(mobileTrigger.id, 'time-picker-d2m-mobile-trigger');
    assert.equal(desktopTrigger.isConnected, false);
    assert.equal(mobileTrigger.isConnected, true);
    assert.equal(doc.activeElement, doc.body);

    flushRaf();
    assert.equal(doc.activeElement, mobileTrigger);

    // 2. Mobile -> Desktop: open on mobile, then switch back to desktop while closing
    flushSync(() => {
      root.render(
        React.createElement(ResponsivePickerHarness, {
          layerId: 'time-picker-m2d',
          isMobile: true,
          isOpen: true,
          onTriggerRef: captureTrigger,
        }),
      );
    });
    const mobileTrigger2 = triggerBox.current;
    assert.ok(mobileTrigger2);
    assert.equal(mobileTrigger2.id, 'time-picker-m2d-mobile-trigger');
    flushRaf();
    assert.equal(doc.activeElement?.id, 'time-picker-m2d-confirm');

    flushSync(() => {
      root.render(
        React.createElement(ResponsivePickerHarness, {
          layerId: 'time-picker-m2d',
          isMobile: false,
          isOpen: false,
          onTriggerRef: captureTrigger,
        }),
      );
    });
    const desktopTrigger2 = triggerBox.current;
    assert.ok(desktopTrigger2);
    assert.equal(desktopTrigger2.id, 'time-picker-m2d-desktop-trigger');
    assert.equal(mobileTrigger2.isConnected, false);
    assert.equal(desktopTrigger2.isConnected, true);
    assert.equal(doc.activeElement, doc.body);

    flushRaf();
    assert.equal(doc.activeElement, desktopTrigger2);

    flushSync(() => {
      root.unmount();
    });
  });
});

test('useModalKeyboardFocus preserves unchanged trigger restoration, user focus handoff, and session generation guard', async () => {
  await withMiniDom(({ doc, flushRaf }) => {
    const container = doc.createElement('div');
    const outsideBtn = doc.createElement('button');
    outsideBtn.id = 'outside-btn';
    doc.body.appendChild(outsideBtn);
    doc.body.appendChild(container);
    const root = createRoot(container as unknown as Element);

    const triggerBox: { current: MiniNode | null } = { current: null };
    const captureTrigger = (el: HTMLButtonElement | null) => {
      if (el) {
        triggerBox.current = el as unknown as MiniNode;
      }
    };

    // 1. Unchanged trigger button restores normally on close
    flushSync(() => {
      root.render(
        React.createElement(ResponsivePickerHarness, {
          layerId: 'picker-normal',
          isMobile: false,
          isOpen: true,
          onTriggerRef: captureTrigger,
        }),
      );
    });
    const stableTrigger = triggerBox.current;
    assert.ok(stableTrigger);
    flushRaf();
    assert.equal(doc.activeElement?.id, 'picker-normal-confirm');

    flushSync(() => {
      root.render(
        React.createElement(ResponsivePickerHarness, {
          layerId: 'picker-normal',
          isMobile: false,
          isOpen: false,
          onTriggerRef: captureTrigger,
        }),
      );
    });
    assert.equal(doc.activeElement, doc.body);
    flushRaf();
    assert.equal(doc.activeElement, stableTrigger);

    // 2. If user already focused another element before cleanup rAF, do not steal focus
    flushSync(() => {
      root.render(
        React.createElement(ResponsivePickerHarness, {
          layerId: 'picker-external-focus',
          isMobile: false,
          isOpen: true,
          onTriggerRef: captureTrigger,
        }),
      );
    });
    flushRaf();
    flushSync(() => {
      root.render(
        React.createElement(ResponsivePickerHarness, {
          layerId: 'picker-external-focus',
          isMobile: true,
          isOpen: false,
          onTriggerRef: captureTrigger,
        }),
      );
    });
    outsideBtn.focus();
    assert.equal(doc.activeElement, outsideBtn);
    flushRaf();
    assert.equal(doc.activeElement, outsideBtn);

    // 3. Session generation guard: a newer open modal layer prevents stale cleanup rAF from stealing focus
    flushSync(() => {
      root.render(
        React.createElement(ResponsivePickerHarness, {
          layerId: 'picker-gen-guard',
          isMobile: false,
          isOpen: true,
          onTriggerRef: captureTrigger,
        }),
      );
    });
    flushRaf();
    flushSync(() => {
      root.render(
        React.createElement(ResponsivePickerHarness, {
          layerId: 'picker-gen-guard',
          isMobile: true,
          isOpen: false,
          onTriggerRef: captureTrigger,
        }),
      );
    });
    assert.equal(doc.activeElement, doc.body);
    const unregisterNewerLayer = registerTransientModalLayer('newer-modal-session');
    try {
      flushRaf();
      // Stale cleanup rAF must yield to the newer generation instead of focusing the trigger
      assert.equal(doc.activeElement, doc.body);
    } finally {
      unregisterNewerLayer();
    }

    flushSync(() => {
      root.unmount();
    });
  });
});
