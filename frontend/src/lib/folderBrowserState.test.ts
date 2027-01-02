import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { FolderBrowserModal } from '../components/FolderBrowserModal.tsx';
import {
  deriveImmediateChildDirectories,
  getParentDirectoryPath,
  inferStorageRootPath,
  normalizeDirectoryPath,
  parseDirectoryBreadcrumbs,
} from './folderBrowserState.ts';
import { mergeDirectoryOptions, validateCreateSubfolderInput } from './folderValidation.ts';
import { assertNoDemoComparisonCopy } from './testAssertions.ts';

test('inferStorageRootPath detects NAS pool data root and POSIX / roots cleanly', () => {
  assert.equal(
    inferStorageRootPath(
      [
        '/nas/pool0/u10001/data',
        '/nas/pool0/u10001/data/Photos',
        '/nas/pool0/u10001/data/Photos/2026',
      ],
      '/nas/pool0/u10001/data/Photos',
    ),
    '/nas/pool0/u10001/data',
  );
  assert.equal(
    inferStorageRootPath(['/Backup/Photos', '/Backup/FamilyVideo'], '/Backup/Photos'),
    '/',
  );
  assert.equal(inferStorageRootPath([], ''), '');
});

test('getParentDirectoryPath returns null at storage root and walks parent step-by-step', () => {
  const nasRoot = '/nas/pool0/u10001/data';
  assert.equal(getParentDirectoryPath(nasRoot, nasRoot), null);
  assert.equal(
    getParentDirectoryPath('/nas/pool0/u10001/data/Photos', nasRoot),
    '/nas/pool0/u10001/data',
  );
  assert.equal(
    getParentDirectoryPath('/nas/pool0/u10001/data/Photos/2026 ', nasRoot),
    '/nas/pool0/u10001/data/Photos',
  );
  assert.equal(getParentDirectoryPath('/', '/'), null);
  assert.equal(getParentDirectoryPath('/Backup/Photos', '/'), '/Backup');
  assert.equal(getParentDirectoryPath('/Backup', '/'), '/');
});

test('parseDirectoryBreadcrumbs builds clickable ancestor segments preserving folder spacing', () => {
  const nasRoot = '/nas/pool0/u10001/data';
  assert.deepEqual(
    parseDirectoryBreadcrumbs('/nas/pool0/u10001/data/Photos/2026 ', nasRoot),
    [
      { label: '/nas/pool0/u10001/data', path: '/nas/pool0/u10001/data' },
      { label: 'Photos', path: '/nas/pool0/u10001/data/Photos' },
      { label: '2026 ', path: '/nas/pool0/u10001/data/Photos/2026 ' },
    ],
  );
  assert.deepEqual(parseDirectoryBreadcrumbs('/Backup/Photos', '/'), [
    { label: '根目录', path: '/' },
    { label: 'Backup', path: '/Backup' },
    { label: 'Photos', path: '/Backup/Photos' },
  ]);
});

test('deriveImmediateChildDirectories returns strictly 1-level children without flat dumping', () => {
  const mixed = [
    '/nas/pool0/u10001/data',
    '/nas/pool0/u10001/data/Photos',
    '/nas/pool0/u10001/data/Photos/2026',
    '/nas/pool0/u10001/data/Photos/2026 ',
    '/nas/pool0/u10001/data/FamilyVideo',
    '/nas/pool0/u10001/data/Documents',
  ];

  assert.deepEqual(
    deriveImmediateChildDirectories('/nas/pool0/u10001/data', mixed),
    [
      { name: 'Documents', path: '/nas/pool0/u10001/data/Documents' },
      { name: 'FamilyVideo', path: '/nas/pool0/u10001/data/FamilyVideo' },
      { name: 'Photos', path: '/nas/pool0/u10001/data/Photos' },
    ],
  );

  assert.deepEqual(
    deriveImmediateChildDirectories('/nas/pool0/u10001/data/Photos', mixed),
    [
      { name: '2026', path: '/nas/pool0/u10001/data/Photos/2026' },
      { name: '2026 ', path: '/nas/pool0/u10001/data/Photos/2026 ' },
    ],
  );

  // Sparse remote list exposes intermediate /Backup folder at '/' level
  assert.deepEqual(deriveImmediateChildDirectories('/', ['/Backup/Photos', '/Backup/Videos']), [
    { name: 'Backup', path: '/Backup' },
  ]);
  assert.equal(normalizeDirectoryPath('/nas/pool0/u10001/data/'), '/nas/pool0/u10001/data');
});

test('FolderBrowserModal empty state, directory drilldown merge, cross-platform validation & case conflict guards', () => {
  const dirs = ['/nas/pool0/u10001/data/Photos'];
  assert.equal(validateCreateSubfolderInput('', 'New').valid, false);
  for (const okName of ['My Photos', 'Config', 'NULL', 'COM10', 'v1.0', 'NUL 2', '中'.repeat(85)]) {
    const okRes = validateCreateSubfolderInput(dirs[0], okName, ['Existing', 'Archive_2026']);
    assert.equal(okRes.valid, true, okName);
    assert.equal(okRes.nextPath, `/nas/pool0/u10001/data/Photos/${okName}`);
    assert.equal(okRes.isLiveError, false);
  }
  for (const badLive of [
    '../../etc',
    'a/b',
    'a\\b',
    '.',
    '..',
    '.hidden',
    ' Photos',
    '   ',
    'bad\x7fname',
    'bad\u200bname',
    'bad\u202ename',
    '\ufeffbom',
    'a<b',
    'a>b',
    'a:b',
    'a"b',
    'a|b',
    'a?b',
    'a*b',
    'NUL.',
    'nul.txt',
    'CON .bak',
    'a'.repeat(121),
    '中'.repeat(86),
  ]) {
    const res = validateCreateSubfolderInput(dirs[0], badLive);
    assert.equal(res.valid, false, badLive);
    assert.equal(res.isLiveError, true, badLive);
    assert.equal(res.code, 'INVALID_SUBFOLDER_NAME', badLive);
  }
  const internalRes = validateCreateSubfolderInput(dirs[0], '.xiaomi-plugin-hub-staging');
  assert.equal(internalRes.valid, false);
  assert.equal(internalRes.isLiveError, true);
  assert.equal(internalRes.code, 'RESERVED_INTERNAL_DIR_DENIED');

  for (const badSubmit of ['NUL', 'Con', 'PRN', 'AUX', 'COM0', 'COM1', 'LPT9', 'COM¹', 'LPT³', 'v1.', 'My ', '2026 ']) {
    const res = validateCreateSubfolderInput(dirs[0], badSubmit);
    assert.equal(res.valid, false, badSubmit);
    assert.equal(res.isLiveError, false, badSubmit);
    assert.equal(res.code, 'INVALID_SUBFOLDER_NAME', badSubmit);
  }

  const caseConflict = validateCreateSubfolderInput(dirs[0], 'existing', ['Existing', 'Archive_2026']);
  assert.equal(caseConflict.valid, false);
  assert.equal(caseConflict.isLiveError, false);
  assert.equal(caseConflict.code, 'SUBFOLDER_CASE_CONFLICT');
  assert.equal(validateCreateSubfolderInput(dirs[0], 'Existing', ['Existing', 'Archive_2026']).valid, true);

  const merged = mergeDirectoryOptions(['/data/share', '/data/share/Backups'], ['/data/share/Backups'], { preservePaths: ['/data/share/Backups/z_new'] });
  assert.equal(merged.includes('/data/share/Backups/z_new'), true);
  const folderHtml = renderToStaticMarkup(React.createElement(FolderBrowserModal, {
    modalId: 'empty', title: '选择', storageLabel: 'NAS', directories: [], initialPath: '', onCancel: () => undefined, onConfirm: () => undefined,
  }));
  assert.ok(folderHtml.includes('data-testid="folder-browser-empty-list"'));
  assert.ok(folderHtml.includes('data-testid="folder-browser-empty-path"'));
  assert.ok(!folderHtml.includes('data-testid="folder-browser-selected-path"'));
  assert.ok(folderHtml.includes('data-testid="folder-browser-action-bar"'));
  assert.match(folderHtml, /<button[^>]*disabled=""[^>]*data-testid="folder-browser-up-btn"/);
  assert.match(folderHtml, /<button[^>]*disabled=""[^>]*data-testid="folder-browser-refresh-btn"/);
  assert.match(folderHtml, /<button[^>]*disabled=""[^>]*data-testid="folder-browser-copy-btn"/);
  assert.ok(folderHtml.includes('hg-folder-new-row'));
  assert.ok(folderHtml.includes('hg-folder-btn-label'));
  assertNoDemoComparisonCopy(folderHtml, 'FolderBrowserModal');

  const emptyWithBrowseHtml = renderToStaticMarkup(React.createElement(FolderBrowserModal, {
    modalId: 'empty-browse',
    title: '选择',
    storageLabel: 'NAS',
    directories: [],
    initialPath: '',
    onBrowseDirectory: () => undefined,
    onCancel: () => undefined,
    onConfirm: () => undefined,
  }));
  const emptyWithBrowseRefreshBtn =
    emptyWithBrowseHtml.match(/<button[^>]*data-testid="folder-browser-refresh-btn"[^>]*>/)?.[0] ?? '';
  assert.doesNotMatch(emptyWithBrowseRefreshBtn, /\bdisabled=/);

  const rootHtml = renderToStaticMarkup(React.createElement(FolderBrowserModal, {
    modalId: 'root',
    title: '选择',
    storageLabel: 'NAS',
    directories: ['/nas/pool0/u10001/data', '/nas/pool0/u10001/data/Photos'],
    initialPath: '/nas/pool0/u10001/data',
    onBrowseDirectory: () => undefined,
    onCancel: () => undefined,
    onConfirm: () => undefined,
  }));
  assert.ok(!rootHtml.includes('data-testid="folder-browser-selected-path"'));
  assert.ok(!rootHtml.includes('data-testid="folder-browser-empty-path"'));
  const rootUpBtn = rootHtml.match(/<button[^>]*data-testid="folder-browser-up-btn"[^>]*>/)?.[0] ?? '';
  const rootRefreshBtn = rootHtml.match(/<button[^>]*data-testid="folder-browser-refresh-btn"[^>]*>/)?.[0] ?? '';
  const rootCopyBtn = rootHtml.match(/<button[^>]*data-testid="folder-browser-copy-btn"[^>]*>/)?.[0] ?? '';
  assert.match(rootUpBtn, /\bdisabled=/);
  assert.doesNotMatch(rootRefreshBtn, /\bdisabled=/);
  assert.doesNotMatch(rootCopyBtn, /\bdisabled=/);

  const childErrHtml = renderToStaticMarkup(React.createElement(FolderBrowserModal, {
    modalId: 'child',
    title: '选择',
    storageLabel: 'NAS',
    directories: ['/nas/pool0/u10001/data/Photos', '/nas/pool0/u10001/data/Photos/2026'],
    initialPath: '/nas/pool0/u10001/data/Photos',
    loadError: '读取失败',
    onBrowseDirectory: () => undefined,
    onCancel: () => undefined,
    onConfirm: () => undefined,
  }));
  const childUpBtn = childErrHtml.match(/<button[^>]*data-testid="folder-browser-up-btn"[^>]*>/)?.[0] ?? '';
  assert.doesNotMatch(childUpBtn, /\bdisabled=/);
  assert.ok(childErrHtml.includes('hg-folder-load-error'));
  assert.ok(childErrHtml.includes('data-testid="folder-browser-create-btn"'));
});
