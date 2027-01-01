import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import React from 'react';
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
    /class="hg-modal-danger-box"[^>]*role="alert"[^>]*data-testid="confirm-action-error"[^>]*>服务端停止超时，请稍后重试。<\/div>/,
  );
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
      file: 'DockerWorkbench.tsx',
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
      file: 'WebdavWorkbench.tsx',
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
      file: 'WebdavSharePanel.tsx',
      modalIds: ['webdav-confirm-stop-share-modal'],
      triggerIds: ['webdav-share-stop-btn'],
    },
    {
      file: 'PcBackupWorkbench.tsx',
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
      relPath: 'workbenches/MiCloudBackupWorkbench.tsx',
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
      relPath: 'workbenches/NvrWorkbench.tsx',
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
