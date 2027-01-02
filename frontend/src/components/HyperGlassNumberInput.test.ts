import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { flushSync } from 'react-dom';
import { createRoot } from 'react-dom/client';
import { HyperGlassNumberInput } from './HyperGlassNumberInput';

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
  listeners: Record<string, Array<(event: unknown) => void>> = {};
  style: Record<string, string> = {};
  value = '';
  defaultValue = '';
  type = '';
  disabled = false;
  readOnly = false;
  tabIndex = 0;
  className = '';
  focusCount = 0;

  constructor(nodeType: number, name: string, ownerDocument: MiniDocument) {
    this.nodeType = nodeType;
    this.nodeName = name;
    this.tagName = name;
    this.ownerDocument = ownerDocument;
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
    return child;
  }

  setAttribute(name: string, value: string): void {
    this.attributes[name] = String(value);
    if (name === 'class') this.className = String(value);
  }

  removeAttribute(name: string): void {
    delete this.attributes[name];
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
    this.focusCount += 1;
  }

  dispatchClick(): void {
    const event = {
      type: 'click',
      target: this,
      currentTarget: this,
      bubbles: true,
      cancelable: true,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
      stopPropagation() {},
    };
    let current: MiniNode | null = event.target;
    while (current) {
      for (const listener of current.listeners.click ?? []) {
        listener(event);
      }
      current = current.parentNode;
    }
  }
}

async function withMiniDom<T>(run: (doc: MiniDocument) => T | Promise<T>): Promise<T> {
  const g = globalThis as Record<string, unknown>;
  const saved = {
    window: g.window,
    document: g.document,
    HTMLElement: g.HTMLElement,
    Element: g.Element,
    Node: g.Node,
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
    addEventListener() {},
    removeEventListener() {},
  };
  doc.documentElement = doc.createElement('html');
  doc.body = doc.createElement('body');
  doc.documentElement.appendChild(doc.body);
  const win = {
    document: doc,
    addEventListener() {},
    removeEventListener() {},
    HTMLInputElement: MiniNode,
    HTMLIFrameElement: class {},
  };
  doc.defaultView = win;

  g.window = win;
  g.document = doc;
  g.HTMLElement = MiniNode;
  g.Element = MiniNode;
  g.Node = MiniNode;
  try {
    const result = await run(doc);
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

test('HyperGlassNumberInput preserves React 19 callback ref cleanup on replace and unmount, object ref, and unit focus', async () => {
  await withMiniDom((doc) => {
    const container = doc.createElement('div');
    doc.body.appendChild(container);
    const root = createRoot(container as unknown as Element);

    // 1. Callback ref returning cleanup: called once on replace and once on unmount without null fallback
    const cb1Nodes: Array<HTMLInputElement | null> = [];
    let cb1CleanupCount = 0;
    const cb1: React.RefCallback<HTMLInputElement> = (node) => {
      cb1Nodes.push(node);
      return () => {
        cb1CleanupCount += 1;
      };
    };

    const cb2Nodes: Array<HTMLInputElement | null> = [];
    let cb2CleanupCount = 0;
    const cb2: React.RefCallback<HTMLInputElement> = (node) => {
      cb2Nodes.push(node);
      return () => {
        cb2CleanupCount += 1;
      };
    };

    flushSync(() => {
      root.render(
        React.createElement(HyperGlassNumberInput, {
          ref: cb1,
          value: '30',
          onChange: () => {},
          unit: '秒',
        }),
      );
    });
    assert.equal(cb1Nodes.length, 1);
    assert.equal((cb1Nodes[0] as unknown as MiniNode)?.tagName, 'INPUT');
    assert.equal(cb1CleanupCount, 0);

    // Replace callback ref: cb1 cleanup runs once, cb1 is not called with null, cb2 receives same input node
    flushSync(() => {
      root.render(
        React.createElement(HyperGlassNumberInput, {
          ref: cb2,
          value: '30',
          onChange: () => {},
          unit: '秒',
        }),
      );
    });
    assert.equal(cb1Nodes.length, 1);
    assert.equal(cb1CleanupCount, 1);
    assert.equal(cb2Nodes.length, 1);
    assert.equal(cb2Nodes[0], cb1Nodes[0]);
    assert.equal(cb2CleanupCount, 0);

    // Unmount: cb2 cleanup runs once, cb2 is not called with null
    flushSync(() => {
      root.unmount();
    });
    assert.equal(cb2Nodes.length, 1);
    assert.equal(cb2CleanupCount, 1);

    // 2. Object ref & unit click focusing the internal input
    const container2 = doc.createElement('div');
    doc.body.appendChild(container2);
    const root2 = createRoot(container2 as unknown as Element);
    const objRef = React.createRef<HTMLInputElement>();

    flushSync(() => {
      root2.render(
        React.createElement(HyperGlassNumberInput, {
          ref: objRef,
          value: '30',
          onChange: () => {},
          unit: '秒',
        }),
      );
    });
    const inputNode = objRef.current as unknown as MiniNode | null;
    assert.ok(inputNode !== null);
    assert.equal(inputNode.tagName, 'INPUT');

    const unitSpan = container2.children[0]?.children.find((child) => child.className === 'hg-number-unit');
    assert.ok(unitSpan);
    unitSpan.dispatchClick();
    assert.equal(inputNode.focusCount, 1);

    // Disabled input: clicking unit does not focus
    flushSync(() => {
      root2.render(
        React.createElement(HyperGlassNumberInput, {
          ref: objRef,
          value: '30',
          onChange: () => {},
          unit: '秒',
          disabled: true,
        }),
      );
    });
    const disabledUnitSpan = container2.children[0]?.children.find((child) => child.className === 'hg-number-unit');
    assert.ok(disabledUnitSpan);
    disabledUnitSpan.dispatchClick();
    assert.equal(inputNode.focusCount, 1);

    flushSync(() => {
      root2.unmount();
    });
    assert.equal(objRef.current, null);
  });
});
