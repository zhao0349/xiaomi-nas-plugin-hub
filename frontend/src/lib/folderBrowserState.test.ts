import assert from 'node:assert/strict';
import test from 'node:test';
import {
  deriveImmediateChildDirectories,
  getParentDirectoryPath,
  inferStorageRootPath,
  normalizeDirectoryPath,
  parseDirectoryBreadcrumbs,
} from './folderBrowserState.ts';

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
