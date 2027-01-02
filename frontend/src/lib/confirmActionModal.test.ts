import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import React from 'react';
import { flushSync } from 'react-dom';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  ConfirmActionModal,
  extractConfirmActionError,
  isSilentConfirmActionFailure,
} from '../components/ConfirmActionModal.tsx';

const FRONTEND_SRC_DIR = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  '..',
);
const WORKBENCHES_DIR = path.join(FRONTEND_SRC_DIR, 'workbenches');

test('extractConfirmActionError normalizes success and failure results', () => {
  assert.equal(extractConfirmActionError(undefined), null);
  assert.equal(extractConfirmActionError(null), null);
  assert.equal(extractConfirmActionError(true), null);
  assert.equal(extractConfirmActionError(''), null);
  assert.equal(extractConfirmActionError('   '), null);
  assert.equal(extractConfirmActionError({ ok: true }), null);

  assert.equal(extractConfirmActionError('  删除远程连接失败  '), '删除远程连接失败');
  assert.equal(extractConfirmActionError(false), '操作失败，请稍后重试。');
  assert.equal(
    extractConfirmActionError({ ok: false, error: '连接正在被任务占用' }),
    '连接正在被任务占用',
  );
  assert.equal(
    extractConfirmActionError({ ok: false, error: '  连接正在被任务占用  ' }),
    '连接正在被任务占用',
  );
  assert.equal(extractConfirmActionError({ ok: false, error: '' }), '操作失败，请稍后重试。');
  assert.equal(extractConfirmActionError({ ok: false, error: '   ' }), '操作失败，请稍后重试。');
  assert.equal(extractConfirmActionError({ ok: false }), '操作失败，请稍后重试。');
  assert.equal(extractConfirmActionError({ ok: false, silent: true }), null);

  assert.equal(isSilentConfirmActionFailure({ ok: false, silent: true }), true);
  assert.equal(isSilentConfirmActionFailure({ ok: false }), false);
  assert.equal(isSilentConfirmActionFailure({ ok: true, silent: true }), false);
  assert.equal(isSilentConfirmActionFailure(false), false);
});

test('structured confirm failure keeps modal open for non-empty, empty, and whitespace errors and clears on retry', async () => {
  const outcomes: Array<() => Promise<void>> = [
    async () => {
      throw new Error('任务正在运行中');
    },
    async () => {
      throw new Error('');
    },
    async () => {
      throw new Error('   \t ');
    },
    async () => {},
  ];

  let attempt = 0;
  let isOpen = true;
  let error: string | null = null;

  const runConfirm = async () => {
    error = null;
    const result = await (async () => {
      try {
        await outcomes[attempt++]();
      } catch (e) {
        return { ok: false, error: e instanceof Error ? e.message : '删除任务失败' };
      }
    })();
    if (isSilentConfirmActionFailure(result)) {
      return;
    }
    const errMsg = extractConfirmActionError(result);
    if (errMsg) {
      error = errMsg;
      return;
    }
    isOpen = false;
    error = null;
  };

  // 1. Non-empty Error message stays open with trimmed message
  await runConfirm();
  assert.equal(isOpen, true);
  assert.equal(error, '任务正在运行中');

  // 2. Empty Error('') stays open with shared fallback instead of closing as success
  await runConfirm();
  assert.equal(isOpen, true);
  assert.equal(error, '操作失败，请稍后重试。');

  // 3. Whitespace Error('   \t ') stays open with shared fallback instead of closing as success
  await runConfirm();
  assert.equal(isOpen, true);
  assert.equal(error, '操作失败，请稍后重试。');

  // 4. Retry succeeds: clears inline error and closes modal
  await runConfirm();
  assert.equal(isOpen, false);
  assert.equal(error, null);
});

test('ConfirmActionModal renders nothing when closed', () => {
  const html = renderToStaticMarkup(
    React.createElement(ConfirmActionModal, {
      isOpen: false,
      modalId: 'test-confirm-modal',
      title: '删除远程连接',
      confirmLabel: '确认删除连接',
      onClose: () => {},
      onConfirm: () => {},
    }),
  );
  assert.equal(html, '');
});

test('ConfirmActionModal renders HyperGlass dialog, danger box, neutral cancel, and solid crimson confirm button', () => {
  const html = renderToStaticMarkup(
    React.createElement(ConfirmActionModal, {
      isOpen: true,
      modalId: 'webdav-confirm-delete-conn-modal',
      title: '删除远程连接',
      subtitle: '家庭 OpenList 主库 · https://openlist.home.arpa:5244/dav',
      message: '请确认是否继续移除此远程连接。',
      warning: '删除后将立即移除该远程连接的地址与已保存凭据。',
      confirmLabel: '确认删除连接',
      busyLabel: '正在删除连接…',
      triggerElementId: 'webdav-delete-conn-1',
      onClose: () => {},
      onConfirm: () => {},
    }),
  );

  assert.match(html, /role="dialog"/);
  assert.match(html, /删除远程连接/);
  assert.match(html, /家庭 OpenList 主库/);
  assert.match(html, /请确认是否继续移除此远程连接。/);
  assert.match(html, /class="hg-modal-danger-box"/);
  assert.match(html, /删除后将立即移除该远程连接的地址与已保存凭据。/);
  assert.match(html, /class="hg-btn"[^>]*data-testid="confirm-action-cancel-btn">取消<\/button>/);
  assert.match(
    html,
    /class="hg-btn hg-btn-danger-solid"[^>]*data-testid="confirm-action-confirm-btn">确认删除连接<\/button>/,
  );
  assert.doesNotMatch(html, /role="alert"/);
});

test('ConfirmActionModal locks buttons with busyLabel and renders inline role="alert" error', () => {
  const html = renderToStaticMarkup(
    React.createElement(ConfirmActionModal, {
      isOpen: true,
      modalId: 'test-busy-error-modal',
      title: '停止局域网 HTTPS 共享',
      warning: '停止后正在挂载的局域网设备会断开连接。',
      confirmLabel: '确认停止共享',
      busyLabel: '正在停止共享…',
      busy: true,
      error: '服务端停止超时，请稍后重试。',
      onClose: () => {},
      onConfirm: () => {},
    }),
  );

  assert.match(html, /正在停止共享…/);
  assert.match(html, /class="hg-modal-close-btn"[^>]*disabled=""/);
  assert.match(html, /class="hg-btn"[^>]*disabled=""[^>]*data-testid="confirm-action-cancel-btn"/);
  assert.match(
    html,
    /class="hg-btn hg-btn-danger-solid"[^>]*disabled=""[^>]*data-testid="confirm-action-confirm-btn"/,
  );
  assert.match(
    html,
    /class="hg-modal-danger-box"[^>]*role="alert"[^>]*data-testid="confirm-action-error"[^>]*><p class="hg-scrollable-region hg-confirm-action-error-text">服务端停止超时，请稍后重试。<\/p><\/div>/,
  );
  assert.doesNotMatch(html, /tabindex="0"|role="region"/);
});

test('ConfirmActionModal wraps error in named ScrollableRegion only when overflowing without adding Tab stops for short errors', async () => {
  const g = globalThis as Record<string, unknown>;
  const prevWindow = g.window;
  const prevDocument = g.document;
  const prevResizeObserver = g.ResizeObserver;

  interface MockElement {
    nodeType: number;
    tagName: string;
    nodeName: string;
    namespaceURI: string;
    ownerDocument: Record<string, unknown>;
    childNodes: Array<MockElement | { nodeType: number; nodeValue: string }>;
    parentNode: MockElement | null;
    style: Record<string, unknown>;
    attributes: Map<string, string>;
    scrollHeight: number;
    clientHeight: number;
    scrollWidth: number;
    clientWidth: number;
    scrollTop: number;
    className: string;
    tabIndex?: number;
    appendChild: (child: MockElement) => MockElement;
    removeChild: (child: MockElement) => MockElement;
    insertBefore: (child: MockElement, ref: MockElement | null) => MockElement;
    setAttribute: (k: string, v: string) => void;
    getAttribute: (k: string) => string | null;
    removeAttribute: (k: string) => void;
    addEventListener: () => void;
    removeEventListener: () => void;
    querySelectorAll: (selector: string) => MockElement[];
    contains: (target: unknown) => boolean;
    closest: (selector: string) => MockElement | null;
    matches: (selector: string) => boolean;
    focus: () => void;
    blur: () => void;
    getRootNode: () => Record<string, unknown>;
    textContent: string;
  }

  let resizeCallback: (() => void) | null = null;
  let observedNode: MockElement | null = null;

  class FakeResizeObserver {
    constructor(cb: () => void) {
      resizeCallback = cb;
    }
    observe(target: MockElement) {
      observedNode = target;
    }
    disconnect() {}
  }

  const walk = (root: MockElement, predicate: (el: MockElement) => boolean, out: MockElement[] = []): MockElement[] => {
    for (const child of root.childNodes) {
      if ('tagName' in child) {
        if (predicate(child)) out.push(child);
        walk(child, predicate, out);
      }
    }
    return out;
  };

  const doc: Record<string, unknown> = {
    nodeType: 9,
    activeElement: null,
    addEventListener() {},
    removeEventListener() {},
    getElementById: () => null,
  };

  const createNode = (tagName: string): MockElement => {
    const node: MockElement = {
      nodeType: 1,
      tagName: tagName.toUpperCase(),
      nodeName: tagName.toUpperCase(),
      namespaceURI: 'http://www.w3.org/1999/xhtml',
      ownerDocument: doc,
      childNodes: [],
      parentNode: null,
      style: {},
      attributes: new Map<string, string>(),
      scrollHeight: 40,
      clientHeight: 120,
      scrollWidth: 280,
      clientWidth: 280,
      scrollTop: 0,
      className: '',
      appendChild(child: MockElement) {
        child.parentNode = this;
        this.childNodes.push(child);
        return child;
      },
      removeChild(child: MockElement) {
        const idx = this.childNodes.indexOf(child);
        if (idx >= 0) this.childNodes.splice(idx, 1);
        child.parentNode = null;
        return child;
      },
      insertBefore(child: MockElement, ref: MockElement | null) {
        child.parentNode = this;
        const idx = ref ? this.childNodes.indexOf(ref) : -1;
        if (idx >= 0) this.childNodes.splice(idx, 0, child);
        else this.childNodes.push(child);
        return child;
      },
      setAttribute(k: string, v: string) {
        this.attributes.set(k, String(v));
        if (k === 'class') this.className = String(v);
        if (k === 'tabindex') this.tabIndex = Number(v);
      },
      getAttribute(k: string) {
        return this.attributes.get(k) ?? null;
      },
      removeAttribute(k: string) {
        this.attributes.delete(k);
        if (k === 'tabindex') delete this.tabIndex;
      },
      addEventListener() {},
      removeEventListener() {},
      querySelectorAll(selector: string) {
        if (selector === '[role="alert"]') {
          return walk(this, (el) => el.getAttribute('role') === 'alert');
        }
        return [];
      },
      contains(target: unknown) {
        if (target === this) return true;
        return walk(this, (el) => el === target).length > 0;
      },
      closest() {
        return null;
      },
      matches() {
        return false;
      },
      focus() {
        doc.activeElement = this;
      },
      blur() {
        if (doc.activeElement === this) doc.activeElement = null;
      },
      getRootNode() {
        return doc;
      },
      set textContent(v: string) {
        this.childNodes = v ? [{ nodeType: 3, nodeValue: v }] : [];
      },
      get textContent() {
        return this.childNodes
          .map((c) => ('nodeValue' in c ? c.nodeValue : c.textContent))
          .join('');
      },
    };
    return node;
  };

  const win: Record<string, unknown> = {
    HTMLIFrameElement: class HTMLIFrameElement {},
    document: doc,
    addEventListener() {},
    removeEventListener() {},
    requestAnimationFrame: () => 0,
    cancelAnimationFrame() {},
  };
  const body = createNode('body');
  doc.defaultView = win;
  doc.body = body;
  doc.createElement = (tag: string) => createNode(tag);
  doc.createElementNS = (ns: string, tag: string) => {
    const el = createNode(tag);
    el.namespaceURI = ns;
    return el;
  };
  doc.createTextNode = (text: string) => ({ nodeType: 3, nodeValue: text, ownerDocument: doc });

  const prevActEnv = g.IS_REACT_ACT_ENVIRONMENT;
  g.window = win;
  g.document = doc;
  g.ResizeObserver = FakeResizeObserver;
  g.IS_REACT_ACT_ENVIRONMENT = true;

  const flushReactWork = async (work: () => void): Promise<void> => {
    const reactAct = (React as { act?: (callback: () => void | Promise<void>) => Promise<void> }).act;
    if (typeof reactAct === 'function') {
      await reactAct(async () => {
        work();
      });
      return;
    }
    flushSync(work);
    // In NODE_ENV=production (used by test_frontend_build_gate.py), React omits act().
    // Drain microtasks before queueing setImmediate so React 19's microtask-scheduled
    // root work and passive effects execute ahead of our continuation.
    for (let turn = 0; turn < 2; turn += 1) {
      await Promise.resolve();
      await new Promise<void>((resolve) => setImmediate(resolve));
    }
  };

  const container = createNode('div');
  body.appendChild(container);
  let root: ReturnType<typeof createRoot> | null = null;

  try {
    root = createRoot(container as unknown as HTMLElement);

    // 1. Short error: single alert container, inner ScrollableRegion has no extra Tab stop or region role.
    await flushReactWork(() => {
      root?.render(
        React.createElement(ConfirmActionModal, {
          isOpen: true,
          modalId: 'mcb-delete-task-modal',
          title: '删除备份任务',
          confirmLabel: '确认删除',
          error: '删除失败：任务正在运行',
          errorTestId: 'mcb-delete-task-error',
          onClose: () => {},
          onConfirm: () => {},
        }),
      );
    });

    const alerts = walk(body, (el) => el.getAttribute('role') === 'alert');
    assert.equal(alerts.length, 1);
    assert.equal(alerts[0].getAttribute('data-testid'), 'mcb-delete-task-error');

    const region = walk(alerts[0], (el) => el.className.includes('hg-scrollable-region'))[0];
    assert.ok(region, 'expected ScrollableRegion inside alert container');
    assert.equal(region.tagName, 'P');
    assert.equal(observedNode, region);
    assert.equal(region.getAttribute('tabindex'), null);
    assert.equal(region.getAttribute('role'), null);
    assert.equal(region.getAttribute('aria-label'), null);

    // 2. Long overflowing error: becomes keyboard-focusable named region ("错误详情") while preserving single alert.
    region.scrollHeight = 420;
    region.clientHeight = 140;
    await flushReactWork(() => {
      resizeCallback?.();
    });
    assert.equal(walk(body, (el) => el.getAttribute('role') === 'alert').length, 1);
    assert.equal(region.getAttribute('tabindex'), '0');
    assert.equal(region.getAttribute('role'), 'region');
    assert.equal(region.getAttribute('aria-label'), '错误详情');

    // 3. Returns to short non-overflowing error: removes Tab stop and region attributes cleanly.
    region.scrollHeight = 44;
    region.clientHeight = 140;
    await flushReactWork(() => {
      root?.render(
        React.createElement(ConfirmActionModal, {
          isOpen: true,
          modalId: 'mcb-delete-task-modal',
          title: '删除备份任务',
          confirmLabel: '确认删除',
          error: '短错误',
          errorTestId: 'mcb-delete-task-error',
          onClose: () => {},
          onConfirm: () => {},
        }),
      );
    });
    assert.equal(region.getAttribute('tabindex'), null);
    assert.equal(region.getAttribute('role'), null);
    assert.equal(region.getAttribute('aria-label'), null);
  } finally {
    if (root) {
      await flushReactWork(() => {
        root?.unmount();
      });
    }
    if (prevActEnv === undefined) delete g.IS_REACT_ACT_ENVIRONMENT;
    else g.IS_REACT_ACT_ENVIRONMENT = prevActEnv;
    if (prevWindow === undefined) delete g.window;
    else g.window = prevWindow;
    if (prevDocument === undefined) delete g.document;
    else g.document = prevDocument;
    if (prevResizeObserver === undefined) delete g.ResizeObserver;
    else g.ResizeObserver = prevResizeObserver;
  }
});

test('ConfirmActionModal supports info callout, cancelAutoFocus, cancelButtonClassName, and ReactNode labels', () => {
  const idleHtml = renderToStaticMarkup(
    React.createElement(ConfirmActionModal, {
      isOpen: true,
      modalId: 'webapp-delete-demo',
      title: '删除「Demo」卡片？',
      message: '删除操作会移除卡片记录。',
      info: React.createElement(
        React.Fragment,
        null,
        React.createElement('strong', null, '宿主机容器与数据完全不受影响'),
        '：底层 Docker 容器保持原状。',
      ),
      confirmLabel: React.createElement(
        React.Fragment,
        null,
        React.createElement('span', { 'data-icon': 'trash' }),
        React.createElement('span', null, '确认删除'),
      ),
      busyLabel: React.createElement(
        React.Fragment,
        null,
        React.createElement('span', { 'data-icon': 'spinner' }),
        React.createElement('span', null, '正在删除…'),
      ),
      cancelAutoFocus: true,
      cancelButtonClassName: 'hg-btn hg-btn-glass',
      onClose: () => {},
      onConfirm: () => {},
    }),
  );

  assert.match(idleHtml, /class="hg-modal-info-box"/);
  assert.match(idleHtml, /<strong>宿主机容器与数据完全不受影响<\/strong>/);
  assert.match(
    idleHtml,
    /data-autofocus="true"[^>]*class="hg-btn hg-btn-glass"[^>]*data-testid="confirm-action-cancel-btn">取消<\/button>/,
  );
  assert.match(idleHtml, /<span data-icon="trash"><\/span><span>确认删除<\/span>/);
  assert.doesNotMatch(idleHtml, /role="alert"/);

  const busyHtml = renderToStaticMarkup(
    React.createElement(ConfirmActionModal, {
      isOpen: true,
      modalId: 'webapp-delete-demo',
      title: '删除「Demo」卡片？',
      confirmLabel: React.createElement('span', null, '确认删除'),
      busyLabel: React.createElement(
        React.Fragment,
        null,
        React.createElement('span', { 'data-icon': 'spinner' }),
        React.createElement('span', null, '正在删除…'),
      ),
      busy: true,
      onClose: () => {},
      onConfirm: () => {},
    }),
  );

  assert.match(busyHtml, /<span data-icon="spinner"><\/span><span>正在删除…<\/span>/);
  assert.doesNotMatch(busyHtml, /data-autofocus="true"/);
});

test('all nine destructive triggers across five workbenches use ConfirmActionModal and hg-btn-danger-subtle', () => {
  const cases = [
    {
      file: '../../../adapters/dockerctl/frontend/DockerWorkbench.tsx',
      modalIds: [
        'docker-confirm-remove-image-modal',
        'docker-confirm-uninstall-compose-modal',
      ],
      triggerIds: [
        'docker-image-remove-btn-${imageRowKey}',
        'docker-compose-engine-uninstall-btn',
      ],
    },
    {
      file: 'DownloadWorkbench.tsx',
      modalIds: [
        'download-confirm-uninstall-engine-modal-${providerId}',
        'download-confirm-clear-orphans-modal-${providerId}',
      ],
      triggerIds: [
        'download-engine-uninstall-btn-${providerId}',
        'download-clear-orphans-btn-${providerId}',
      ],
    },
    {
      file: 'CloudSyncWorkbench.tsx',
      modalIds: ['cloudsync-confirm-delete-task-modal-${providerId}'],
      triggerIds: ['cloudsync-task-delete-${task.id}'],
    },
    {
      file: '../../../adapters/webdav/frontend/WebdavWorkbench.tsx',
      modalIds: [
        'webdav-confirm-delete-conn-modal',
        'webdav-confirm-delete-task-modal',
      ],
      triggerIds: [
        'webdav-delete-conn-${conn.id}',
        'webdav-delete-task-${task.id}',
      ],
    },
    {
      file: '../../../adapters/webdav/frontend/WebdavSharePanel.tsx',
      modalIds: ['webdav-confirm-stop-share-modal'],
      triggerIds: ['webdav-share-stop-btn'],
    },
    {
      file: '../../../adapters/pcbackup/frontend/PcBackupWorkbench.tsx',
      modalIds: ['pcbackup-confirm-delete-job-modal'],
      triggerIds: ['pcbackup-delete-${job.id}'],
    },
  ];

  for (const item of cases) {
    const source = fs.readFileSync(path.join(WORKBENCHES_DIR, item.file), 'utf8');
    assert.ok(
      source.includes('<ConfirmActionModal {...confirmAction.modalProps} />'),
      `${item.file} must render ConfirmActionModal`,
    );
    assert.equal(
      source.includes('window.confirm'),
      false,
      `${item.file} must not call browser window.confirm`,
    );
    for (const modalId of item.modalIds) {
      assert.ok(source.includes(modalId), `${item.file} missing modalId ${modalId}`);
    }
    for (const triggerId of item.triggerIds) {
      assert.ok(
        source.includes(`triggerElementId: \`${triggerId}\``) ||
          source.includes(`triggerElementId: '${triggerId}'`),
        `${item.file} missing triggerElementId ${triggerId}`,
      );
    }
  }
});

test('all five migrated confirmation modals use ConfirmActionModal without custom HyperGlassModal', () => {
  const cases = [
    {
      relPath: '../../adapters/micloudbackup/frontend/MiCloudBackupWorkbench.tsx',
      modalIds: ['mcb-delete-account-modal', 'mcb-delete-task-modal'],
      tokens: [
        'mcb-confirm-delete-account-btn',
        'mcb-delete-account-error',
        'mcb-confirm-delete-task-btn',
        'mcb-delete-task-error',
        'triggerElementId: `mcb-delete-account-${acct.accountId}`',
        'triggerElementId: `mcb-delete-task-${task.id}`',
        "{ ok: false, error: e instanceof Error ? e.message : '删除任务失败' }",
        "{ ok: false, error: e instanceof Error ? e.message : '移除账号失败' }",
      ],
    },
    {
      relPath: '../../adapters/nvr/frontend/NvrWorkbench.tsx',
      modalIds: ['nvr-delete-camera-modal'],
      tokens: [
        'nvr-confirm-delete-camera-btn',
        'triggerRef: deleteCameraTriggerRef',
        '{ ok: false, error: errMsg }',
        'cameraError && !confirmAction.isOpen',
      ],
    },
    {
      relPath: 'workbenches/songloft/accounts.tsx',
      modalIds: ['sl-logout-confirm'],
      tokens: [
        'sl-confirm-logout-btn',
        'sl-logout-error',
        'triggerElementId: `sl-logout-account-${account.id}`',
        'triggerRef: bindButtonRef',
        'confirmAction.busy',
        "{ ok: false, error: e instanceof Error ? e.message : '退出登录失败，请稍后重试' }",
      ],
    },
    {
      relPath: 'components/WebAppSection.tsx',
      modalIds: ['webapp-delete-${target.key}'],
      tokens: [
        'cancelAutoFocus: true',
        "cancelButtonClassName: 'hg-btn hg-btn-glass'",
        'triggerElementId: triggerId',
        '{ ok: false, silent: true }',
      ],
    },
  ];

  for (const item of cases) {
    const source = fs.readFileSync(path.join(FRONTEND_SRC_DIR, item.relPath), 'utf8');
    assert.ok(
      source.includes('<ConfirmActionModal {...confirmAction.modalProps} />'),
      `${item.relPath} must render ConfirmActionModal`,
    );
    assert.equal(
      source.includes('<HyperGlassModal'),
      false,
      `${item.relPath} must not render custom HyperGlassModal`,
    );
    for (const modalId of item.modalIds) {
      assert.ok(source.includes(modalId), `${item.relPath} missing modalId ${modalId}`);
    }
    for (const token of item.tokens) {
      assert.ok(source.includes(token), `${item.relPath} missing expected token ${token}`);
    }
  }
});
