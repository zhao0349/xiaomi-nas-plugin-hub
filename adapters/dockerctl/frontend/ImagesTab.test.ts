import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { flushSync } from 'react-dom';
import { createRoot } from 'react-dom/client';
import { DockerWorkbench } from './DockerWorkbench.tsx';
import type { DockerLiveSnapshotSeed } from './model.ts';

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
  getElementById: (id: string) => MiniNode | null;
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
  style: Record<string, unknown> = {
    setProperty(name: string, val: string) {
      this[name] = val;
    },
    removeProperty(name: string) {
      delete this[name];
    },
  };
  offsetLeft = 0;
  offsetTop = 0;
  offsetWidth = 80;
  offsetHeight = 32;
  private _value = '';
  defaultValue = '';
  checked = false;
  defaultChecked = false;
  type = '';
  disabled = false;
  readOnly = false;
  hidden = false;
  tabIndex = 0;
  className = '';
  id = '';
  oninput: unknown = null;
  onchange: unknown = null;

  constructor(nodeType: number, name: string, ownerDocument: MiniDocument) {
    this.nodeType = nodeType;
    this.nodeName = name;
    this.tagName = name;
    this.ownerDocument = ownerDocument;
  }

  get value(): string {
    return this._value;
  }

  set value(next: string) {
    this._value = String(next);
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

  get textContent(): string {
    if (this.nodeType === 3) {
      return this.nodeValue;
    }
    return this.childNodes.map((child) => child.textContent).join('');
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
    const str = String(value);
    this.attributes[name] = str;
    if (name === 'class') this.className = str;
    if (name === 'id') this.id = str;
    if (name === 'type') this.type = str;
    if (name === 'disabled') this.disabled = true;
    if (name === 'hidden') this.hidden = true;
  }

  removeAttribute(name: string): void {
    delete this.attributes[name];
    if (name === 'class') this.className = '';
    if (name === 'id') this.id = '';
    if (name === 'disabled') this.disabled = false;
    if (name === 'hidden') this.hidden = false;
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

  attachEvent(): void {}

  detachEvent(): void {}

  focus(): void {
    this.ownerDocument.activeElement = this;
  }

  dispatchEvent(event: {
    type: string;
    target?: MiniNode;
    currentTarget?: MiniNode;
    bubbles?: boolean;
    cancelable?: boolean;
    defaultPrevented?: boolean;
    preventDefault?: () => void;
    stopPropagation?: () => void;
  }): void {
    const evt: {
      type: string;
      target: MiniNode;
      currentTarget: MiniNode;
      bubbles: boolean;
      cancelable: boolean;
      defaultPrevented: boolean;
      preventDefault: () => void;
      stopPropagation: () => void;
    } = {
      type: event.type,
      target: event.target ?? this,
      currentTarget: this,
      bubbles: event.bubbles ?? true,
      cancelable: event.cancelable ?? true,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
      stopPropagation() {},
    };
    let current: MiniNode | null = evt.target;
    while (current) {
      evt.currentTarget = current;
      for (const listener of current.listeners[evt.type] ?? []) {
        listener(evt);
      }
      if (!evt.bubbles) break;
      current = current.parentNode;
    }
  }
}

function findNode(root: MiniNode, predicate: (node: MiniNode) => boolean): MiniNode | null {
  if (predicate(root)) return root;
  for (const child of root.childNodes) {
    const found = findNode(child, predicate);
    if (found) return found;
  }
  return null;
}

async function withMiniDom<T>(run: (doc: MiniDocument) => T | Promise<T>): Promise<T> {
  const g = globalThis as Record<string, unknown>;
  const saved = {
    window: g.window,
    document: g.document,
    HTMLElement: g.HTMLElement,
    Element: g.Element,
    Node: g.Node,
    fetch: g.fetch,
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
    getElementById(id: string) {
      return findNode(doc.documentElement, (node) => node.id === id);
    },
  };
  doc.documentElement = doc.createElement('html');
  doc.body = doc.createElement('body');
  doc.documentElement.appendChild(doc.body);
  const win = {
    document: doc,
    addEventListener() {},
    removeEventListener() {},
    matchMedia: (query: string) => ({
      matches: false,
      media: query,
      addEventListener() {},
      removeEventListener() {},
      addListener() {},
      removeListener() {},
    }),
    getSelection: () => ({
      anchorNode: null,
      anchorOffset: 0,
      focusNode: null,
      focusOffset: 0,
    }),
    setTimeout: globalThis.setTimeout.bind(globalThis),
    clearTimeout: globalThis.clearTimeout.bind(globalThis),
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
    await Promise.resolve();
    await Promise.resolve();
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

function setSyntheticInputValue(input: MiniNode, nextValue: string): void {
  input.focus();
  input.dispatchEvent({ type: 'focusin', target: input });
  const prevValue = input.value;
  input.value = nextValue;
  const tracker = (input as unknown as { _valueTracker?: { setValue: (val: string) => void } })
    ._valueTracker;
  if (tracker) {
    tracker.setValue(prevValue);
  }
  flushSync(() => {
    input.dispatchEvent({ type: 'input', target: input });
    input.dispatchEvent({ type: 'keyup', target: input });
  });
}

function createSyntheticSnapshot(): DockerLiveSnapshotSeed {
  return {
    containers: [],
    images: [],
    volumes: [],
    networks: [],
    composeStacks: [],
    unconfirmedComposeDeployments: [],
    pendingContainerUpgrades: [],
    composeEngine: null,
    hostPrivilege: null,
  };
}

test('DockerWorkbench preserves ImagesTab pull draft and inline validation error across tab switches without triggering actual pull', async () => {
  await withMiniDom(async (doc) => {
    let fetchCallCount = 0;
    (globalThis as Record<string, unknown>).fetch = () => {
      fetchCallCount += 1;
      throw new Error('Unexpected fetch during synthetic ImagesTab tab-switch regression test');
    };

    const container = doc.createElement('div');
    doc.body.appendChild(container);
    const root = createRoot(container as unknown as Element);

    try {
      flushSync(() => {
        root.render(
          React.createElement(DockerWorkbench, {
            initialLiveSnapshot: createSyntheticSnapshot(),
          }),
        );
      });

      const getByTestId = (testId: string) =>
        findNode(container, (node) => node.getAttribute('data-testid') === testId);
      const getPullInput = () =>
        findNode(
          container,
          (node) => node.tagName === 'INPUT' && node.getAttribute('aria-label') === '镜像名称与标签',
        );

      // 1. Switch to Images tab
      const imagesTabBtn = getByTestId('docker-tab-images');
      assert.ok(imagesTabBtn, 'expected docker-tab-images button');
      flushSync(() => {
        imagesTabBtn.dispatchEvent({ type: 'click', target: imagesTabBtn });
      });

      const pullInput = getPullInput();
      const pullBtn = getByTestId('docker-pull-image-btn');
      assert.ok(pullInput, 'expected pull image input on Images tab');
      assert.ok(pullBtn, 'expected docker-pull-image-btn on Images tab');

      // 2. Enter synthetic invalid image ref and trigger synchronous client validation (no backend pull)
      const invalidDraft = 'nginx:bad tag';
      setSyntheticInputValue(pullInput, invalidDraft);
      assert.equal(pullInput.value, invalidDraft);

      flushSync(() => {
        pullBtn.dispatchEvent({ type: 'click', target: pullBtn });
      });

      const errorBoxBefore = getByTestId('docker-pull-image-error');
      assert.ok(errorBoxBefore, 'expected inline pull validation error after invalid synthetic submit');
      assert.equal(errorBoxBefore.textContent, '镜像名称不能包含空格或换行符。');
      assert.equal(pullInput.getAttribute('aria-invalid'), 'true');
      assert.equal(pullInput.getAttribute('aria-describedby'), 'docker-pull-image-error');
      assert.equal(fetchCallCount, 0);

      // 3. Switch away to Containers tab so ImagesTab unmounts conditionally
      const containersTabBtn = getByTestId('docker-tab-containers');
      assert.ok(containersTabBtn, 'expected docker-tab-containers button');
      flushSync(() => {
        containersTabBtn.dispatchEvent({ type: 'click', target: containersTabBtn });
      });
      assert.equal(getPullInput(), null, 'ImagesTab should unmount when switching to Containers tab');
      assert.equal(getByTestId('docker-pull-image-error'), null);

      // 4. Switch back to Images tab: both synthetic draft and inline error must survive
      flushSync(() => {
        imagesTabBtn.dispatchEvent({ type: 'click', target: imagesTabBtn });
      });

      const pullInputAfter = getPullInput();
      const errorBoxAfter = getByTestId('docker-pull-image-error');
      assert.ok(pullInputAfter, 'expected pull image input after returning to Images tab');
      assert.equal(pullInputAfter.value, invalidDraft);
      assert.ok(errorBoxAfter, 'expected inline pull validation error preserved after tab switch');
      assert.equal(errorBoxAfter.textContent, '镜像名称不能包含空格或换行符。');
      assert.equal(pullInputAfter.getAttribute('aria-invalid'), 'true');
      assert.equal(pullInputAfter.getAttribute('aria-describedby'), 'docker-pull-image-error');

      // 5. Editing draft clears inline error; updated draft also survives switching to Volumes and back
      const updatedDraft = 'ghcr.io/example/demo:draft';
      setSyntheticInputValue(pullInputAfter, updatedDraft);
      assert.equal(pullInputAfter.value, updatedDraft);
      assert.equal(getByTestId('docker-pull-image-error'), null);
      assert.equal(pullInputAfter.getAttribute('aria-invalid'), null);

      const volumesTabBtn = getByTestId('docker-tab-volumes');
      assert.ok(volumesTabBtn, 'expected docker-tab-volumes button');
      flushSync(() => {
        volumesTabBtn.dispatchEvent({ type: 'click', target: volumesTabBtn });
      });
      assert.equal(getPullInput(), null);

      flushSync(() => {
        imagesTabBtn.dispatchEvent({ type: 'click', target: imagesTabBtn });
      });
      const pullInputFinal = getPullInput();
      assert.ok(pullInputFinal, 'expected pull image input after returning from Volumes tab');
      assert.equal(pullInputFinal.value, updatedDraft);
      assert.equal(getByTestId('docker-pull-image-error'), null);
      assert.equal(fetchCallCount, 0, 'no actual pull/fetch operation should be triggered');
    } finally {
      flushSync(() => {
        root.unmount();
      });
      await Promise.resolve();
      await Promise.resolve();
      await new Promise((resolve) => setImmediate(resolve));
    }
  });
});
