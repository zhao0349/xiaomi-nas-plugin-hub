import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { assertNoDemoComparisonCopy } from '../../lib/testAssertions.ts';
import { formatScanFailureMessage } from '../songloft/Settings.tsx';
import { WebdavWorkbench } from '../WebdavWorkbench.tsx';
import {
  canSaveWebdavTask,
  computeWebdavRouteSummary,
  createInitialWebdavTaskForm,
  extractWebdavUrlOrigin,
  formatWebdavConnectionMeta,
  resolveWebdavEditPasswordPolicy,
  setWebdavConnection,
  setWebdavDirection,
  setWebdavDirectoryPath,
  type WebdavConnection,
} from './model.ts';

const SAMPLE_WEBDAV_CONNECTIONS: readonly WebdavConnection[] = [
  {
    id: 'conn-home',
    provider: 'webdav',
    name: '家庭备份盘',
    url: 'https://dav.home.example.com/dav',
    username: 'alice',
    hasPassword: true,
    directories: ['/Backup', '/Backup/Photos'],
  },
  {
    id: 'conn-work',
    provider: 'webdav',
    name: '工作盘',
    url: 'https://dav.work.example.com/dav',
    username: 'bob',
    hasPassword: true,
    directories: ['/Archive'],
  },
];

test('WebDAV route form, boundary spaces, and live SSR empty state without seed connections', () => {
  let form = setWebdavDirectoryPath(createInitialWebdavTaskForm(SAMPLE_WEBDAV_CONNECTIONS), 'nas', '/nas/pool0/u10001/data/Photos');
  form = setWebdavDirectoryPath(form, 'remote', '/Backup/Photos');
  assert.equal(form.name, '');
  assert.equal(canSaveWebdavTask(form), false);
  form = { ...form, name: '家庭相册备份' };
  assert.equal(canSaveWebdavTask(form), true);
  const dlForm = setWebdavDirection(form, 'download');
  assert.equal(computeWebdavRouteSummary(dlForm, SAMPLE_WEBDAV_CONNECTIONS).source, '家庭备份盘 (/Backup/Photos)');

  const switched = setWebdavConnection(form, 'conn-work', SAMPLE_WEBDAV_CONNECTIONS);
  assert.equal(switched.remotePath, '');
  assert.equal(canSaveWebdavTask(switched), false);
  const trail = setWebdavDirectoryPath(switched, 'remote', '/Archive ');
  assert.equal(computeWebdavRouteSummary(trail, SAMPLE_WEBDAV_CONNECTIONS).destination, '工作盘 (/Archive )');

  const liveForm = createInitialWebdavTaskForm([]);
  assert.equal(liveForm.connectionId, '');
  assert.equal(canSaveWebdavTask(liveForm), false);

  const webdavLiveHtml = renderToStaticMarkup(React.createElement(WebdavWorkbench));
  assertNoDemoComparisonCopy(webdavLiveHtml, 'WebdavWorkbench');
  assert.ok(webdavLiveHtml.includes('data-testid="webdav-live-empty-state"'));
  assert.ok(webdavLiveHtml.includes('未读取 · 待连接'));
  assert.ok(!webdavLiveHtml.includes('家庭相册夜间同步'));

  assert.equal(extractWebdavUrlOrigin('https://DAV.Example.COM:443/dav'), 'https://dav.example.com:443');
  assert.equal(extractWebdavUrlOrigin('http://192.168.1.20/webdav'), 'http://192.168.1.20:80');
  assert.equal(extractWebdavUrlOrigin('ftp://192.168.1.20/webdav'), null);

  assert.deepEqual(
    formatWebdavConnectionMeta({ url: 'https://dav.example.com/dav', username: 'alice' }),
    { url: 'https://dav.example.com/dav', username: 'alice', showSeparator: true },
  );
  assert.deepEqual(
    formatWebdavConnectionMeta({ url: 'https://dav.example.com/dav', username: '  ' }),
    { url: 'https://dav.example.com/dav', username: '', showSeparator: false },
  );
  assert.deepEqual(
    formatWebdavConnectionMeta({ url: '  ', username: 'alice' }),
    { url: '', username: 'alice', showSeparator: false },
  );
  assert.deepEqual(
    formatWebdavConnectionMeta({ url: '', username: '' }),
    { url: '', username: '', showSeparator: false },
  );

  assert.equal(formatScanFailureMessage(undefined, false), null);
  assert.equal(formatScanFailureMessage({ status: 'idle', failed_files: 0 }, false), null);
  assert.equal(formatScanFailureMessage({ status: 'idle', failed_files: -1 }, false), null);
  assert.equal(formatScanFailureMessage({ status: 'idle', failed_files: Number.NaN }, false), null);
  assert.equal(
    formatScanFailureMessage({ status: 'scanning', failed_files: 2 }, true),
    '当前扫描已有 2 个文件失败，请稍后检查对应音频文件。',
  );
  assert.equal(
    formatScanFailureMessage({ status: 'idle', failed_files: 3.9 }, false),
    '最近一次扫描有 3 个文件失败，可能因格式不支持或文件损坏，请检查音乐源目录。',
  );

  const origWithSecret = { url: 'https://dav.home.example.com/dav', username: 'alice', hasPassword: true };
  const keepPolicy = resolveWebdavEditPasswordPolicy(origWithSecret, {
    url: 'https://dav.home.example.com:443/next-path',
    username: 'alice',
  });
  assert.equal(keepPolicy.originChanged, false);
  assert.equal(keepPolicy.requiresPasswordReentry, false);
  assert.equal(keepPolicy.canKeepExistingPassword, true);

  assert.equal(
    resolveWebdavEditPasswordPolicy(origWithSecret, {
      url: 'https://dav.other.example.com/dav',
      username: 'alice',
    }).requiresPasswordReentry,
    true,
  );
  assert.equal(
    resolveWebdavEditPasswordPolicy(origWithSecret, {
      url: 'https://dav.home.example.com/dav',
      username: 'bob',
    }).requiresPasswordReentry,
    true,
  );
  const origNoSecret = { url: 'http://192.168.1.50/dav', username: '', hasPassword: false };
  assert.equal(
    resolveWebdavEditPasswordPolicy(origNoSecret, {
      url: 'http://192.168.1.51/dav',
      username: 'bob',
    }).requiresPasswordReentry,
    true,
  );
  assert.equal(
    resolveWebdavEditPasswordPolicy(origNoSecret, {
      url: 'http://192.168.1.51/dav',
      username: '',
    }).requiresPasswordReentry,
    false,
  );
  assert.equal(
    resolveWebdavEditPasswordPolicy(origNoSecret, {
      url: 'http://192.168.1.50/dav',
      username: 'bob',
    }).requiresPasswordReentry,
    false,
  );
});
