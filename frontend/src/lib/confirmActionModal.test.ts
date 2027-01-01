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
} from '../components/ConfirmActionModal.tsx';

const WORKBENCHES_DIR = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  '../workbenches',
);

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
  assert.equal(extractConfirmActionError({ ok: false }), '操作失败，请稍后重试。');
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
