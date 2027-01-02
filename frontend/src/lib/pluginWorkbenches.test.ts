import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { AccountLoginModal, activeQrImage, LoginRequestGate, passwordAttemptRecovery, pollQrLoginStatus, pollTwofaPushStatus, preserveTwofaCodeAfterSelect, startLoginStatusPolling, twofaChannelShortLabel, twofaResendDeadline } from '../../../adapters/micloudbackup/frontend/AccountModals.tsx';
import { MiCloudApiError } from '../../../adapters/micloudbackup/frontend/client.ts';
import { fileURLToPath } from 'node:url';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { resolvePickerPortalTarget } from '../components/AdaptivePicker.tsx';
import {
  acceptLoginEnter,
  closeReservedXiaomiAuthPopup,
  copyTextToClipboard,
  getXiaomiQrPresentation,
  navigateReservedXiaomiAuthPopup,
  openXiaomiAuthTab,
  reserveXiaomiAuthPopup,
  selectElementText,
  XIAOMI_LOGIN_TABS,
  XiaomiAccountLoginModal,
  XiaomiLoginCaptchaField,
  XiaomiLoginImportPanel,
  XiaomiLoginPasswordPanel,
  XiaomiLoginQrPanel,
  XiaomiLoginRedirectPanel,
} from '../components/XiaomiAccountLoginModal.tsx';
import { CloudSyncWorkbench, hasActiveCloudSyncTasks } from '../workbenches/CloudSyncWorkbench.tsx';
import { classifyRunStatusBucket } from '../../../adapters/micloudbackup/frontend/filters.ts';
import { runStatusMeta } from '../../../adapters/micloudbackup/frontend/recoveryGuidance.ts';
import { PcBackupWorkbench, hasActivePcBackupJobs } from '../workbenches/PcBackupWorkbench.tsx';
import { WebdavWorkbench, formatWebdavConnectionMeta } from '../workbenches/WebdavWorkbench.tsx';
import { formatScanFailureMessage } from '../workbenches/songloft/Settings.tsx';
import { openXiaomiAuthPopup, SongloftAccounts, SongloftLoginCode } from '../workbenches/songloft/accounts.tsx';
import { SongloftApiError, SongloftReads } from '../workbenches/songloft/client.ts';
import {
  isXiaomiLoginApiError,
  LoginRequestGate as SharedLoginRequestGate,
  passwordAttemptRecovery as sharedPasswordAttemptRecovery,
  pollTwofaPushStatus as sharedPollTwofaPushStatus,
  startSerialPolling,
} from './xiaomiLoginFlow.ts';
import {
  buildEndpointUrl,
  formatBackendUnavailableMessage,
  resolveWorkbenchRuntimeContext,
  setInlineWorkbenchRuntimeContext,
} from './workbenchClient';
import {
  buildDefaultLanHttpsNasUrl,
  canSaveWebdavTask,
  computeWebdavRouteSummary,
  createInitialCloudSyncState,
  createInitialWebdavTaskForm,
  DEFAULT_PCBACKUP_RETENTION_POLICY,
  executeCloudLogoutRecoveryAction,
  executeCloudLogoutSuccess,
  extractWebdavUrlOrigin,
  formatRemainingPairingSeconds,
  getActiveAccountTasks,
  getCloudExceptionPresentation,
  getCloudLogoutModalPresentation,
  getSelectableDevices,
  getSelectableSourcesForDevice,
  openChangeAppIdFlow,
  openCloudLogoutModal,
  PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE,
  resolveVerifyAppIdFailure,
  resolveWebdavEditPasswordPolicy,
  setCloudLogoutWipeOption,
  setWebdavConnection,
  setWebdavDirection,
  setWebdavDirectoryPath,
  startVerifyAppId,
  normalizeCloudSyncExtensions,
  parseCloudSyncRuleList,
  type WebdavConnection,
} from './pluginWorkbenches.ts';
import { resolveTaskProgressPresentation } from './taskProgressState.ts';
import { assertNoDemoComparisonCopy } from './testAssertions.ts';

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

test('CloudSync App ID verify, live isolation, dual-level logout recovery, and exception routing', () => {
  const live115 = createInitialCloudSyncState('115sync');
  assert.equal(live115.phase, 'unconfigured');
  assert.equal(live115.activeAccount, null);
  assert.deepEqual(getActiveAccountTasks(live115), []);
  const cloudLiveHtml = renderToStaticMarkup(React.createElement(CloudSyncWorkbench, { providerId: '115sync' }));
  assert.ok(cloudLiveHtml.includes('data-testid="cloudsync-workbench-115sync"'));
  assertNoDemoComparisonCopy(cloudLiveHtml, 'CloudSyncWorkbench');
  assert.equal(hasActiveCloudSyncTasks([]), false);
  assert.equal(hasActiveCloudSyncTasks([{ status: 'queued' }]), true);
  assert.equal(hasActiveCloudSyncTasks([{ status: 'transferring' }]), true);
  assert.equal(hasActiveCloudSyncTasks([{ status: 'confirming' }]), true);
  assert.equal(
    hasActiveCloudSyncTasks([{ status: 'completed' }, { status: 'paused' }, { status: 'failed' }]),
    false,
  );

  let state = createInitialCloudSyncState('115sync');
  const origApp = state.savedAppId;
  state = resolveVerifyAppIdFailure(startVerifyAppId(openChangeAppIdFlow(state), 'bad'), 'invalid_app_id');
  assert.equal(state.savedAppId, origApp);

  // Dual-level logout modal & multi-account isolation
  const populatedBase = {
    ...createInitialCloudSyncState('115sync'),
    phase: 'connected' as const,
    savedAppId: '115-open-999999',
    activeAccount: {
      accountId: '115-acct-main',
      accountName: '主账号',
      quotaUsedText: '1.20 TB',
      quotaTotalText: '5.00 TB',
      completedPaths: [{ side: 'NAS' as const, path: '/nas/pool0/u10001/data/Photos' }],
    },
    knownAccounts: {
      '115-acct-main': {
        accountId: '115-acct-main',
        accountName: '主账号',
        quotaUsedText: '1.20 TB',
        quotaTotalText: '5.00 TB',
        completedPaths: [{ side: 'NAS' as const, path: '/nas/pool0/u10001/data/Photos' }],
      },
      '115-acct-studio': {
        accountId: '115-acct-studio',
        accountName: '工作室账号',
        quotaUsedText: '200 GB',
        quotaTotalText: '5.00 TB',
        completedPaths: [],
      },
    },
    tasksByAccountId: {
      '115-acct-main': [
        {
          id: 'cs-1',
          accountId: '115-acct-main',
          name: '家庭相册上云',
          direction: 'upload' as const,
          nasPath: '/nas/pool0/u10001/data/Photos',
          cloudPath: '/Photos',
          schedule: '6h' as const,
          percent: 100,
          serverConfirmedCompleted: true,
          status: 'completed' as const,
          lastRunText: '已完成',
        },
        {
          id: 'cs-2',
          accountId: '115-acct-main',
          name: '影视归档',
          direction: 'upload' as const,
          nasPath: '/nas/pool0/u10001/data/Media',
          cloudPath: '/Media',
          schedule: '24h' as const,
          percent: 60,
          serverConfirmedCompleted: false,
          status: 'transferring' as const,
          lastRunText: '进行中',
        },
      ],
      '115-acct-studio': [],
    },
  };
  let sLog = openCloudLogoutModal(populatedBase);
  assert.equal(getCloudLogoutModalPresentation(sLog).primaryButtonLabel, '退出账号');
  const lv2 = getCloudLogoutModalPresentation(setCloudLogoutWipeOption(sLog, true));
  assert.equal(lv2.primaryButtonLabel, '清理并退出');
  assert.equal(lv2.primaryButtonTone, 'danger');
  assert.equal(lv2.showCompletedPaths, true);
  assert.equal(getActiveAccountTasks(populatedBase).length, 2);
  assert.equal(
    getActiveAccountTasks({ ...populatedBase, activeAccount: populatedBase.knownAccounts['115-acct-studio'] }).length,
    0,
  );
  sLog = executeCloudLogoutSuccess(setCloudLogoutWipeOption(sLog, false));
  assert.equal(getActiveAccountTasks(sLog).length, 0);

  // Recovery actions (timeout_unknown, cleanup_incomplete, pause_failed)
  const unkState = { ...setCloudLogoutWipeOption(openCloudLogoutModal(populatedBase), true), logoutFailure: 'timeout_unknown' as const };
  assert.equal(executeCloudLogoutRecoveryAction(unkState, 'refresh_status').outcome, 'reconciliation_unavailable');
  assert.equal(executeCloudLogoutRecoveryAction(unkState, 'refresh_status', { reconciliationStatus: 'confirmed_connected' }).state.logoutFailure, null);
  assert.equal(executeCloudLogoutRecoveryAction(unkState, 'refresh_status', { reconciliationStatus: 'confirmed_logged_out' }).state.phase, 'qr_connecting');
  assert.equal(executeCloudLogoutRecoveryAction({ ...unkState, logoutFailure: 'cleanup_incomplete' }, 'continue_cleanup').outcome, 'blocked_backend_unconfirmed');
  assert.equal(executeCloudLogoutRecoveryAction({ ...unkState, logoutFailure: 'cleanup_incomplete' }, 'continue_cleanup', { serverConfirmedLoggedOut: true }).outcome, 'cleanup_completed');

  assert.equal(getCloudExceptionPresentation('aliyundrivesync', 'app_id_invalid', 'Cloud').primaryButtonLabel, '更换 App ID');
  assert.equal(getCloudExceptionPresentation('aliyundrivesync', 'auth_expired', 'Cloud').primaryButtonLabel, '重新扫码');
  assert.equal(getCloudExceptionPresentation('aliyundrivesync', 'network_unreachable', 'Cloud').primaryButtonLabel, '↻ 重试');
  assert.equal(resolveTaskProgressPresentation(40, false, 'error').tone, 'danger');
});

test('PCBackup paired devices, authorized source selection, and phase presentation', () => {
  assert.ok(PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE.includes('SMB'));

  assert.equal(buildDefaultLanHttpsNasUrl('http://192.168.31.10:8080/apps/pcbackup', 18443), 'https://192.168.31.10:18443');
  assert.equal(buildDefaultLanHttpsNasUrl('https://[fd00::1]:443/', 18443), 'https://[fd00::1]:18443');
  assert.equal(buildDefaultLanHttpsNasUrl('file:///C:/index.html', 18443), 'https://nas.local:18443');
  assert.equal(formatRemainingPairingSeconds(1605, 1000), '10 分 05 秒');

  const devs = [
    {
      deviceId: 'pc-1',
      deviceName: 'Office-PC',
      clientVersion: '0.1.0',
      protocolVersion: 1,
      createdAt: 100,
      lastSeenAt: 200,
      online: true,
      revoked: false,
      authorizedSources: [
        { sourceId: 's-ok', displayName: 'Work', displayPath: 'D:\\Work', available: true, revoked: false },
        { sourceId: 's-rev', displayName: 'Old', displayPath: 'D:\\Old', available: true, revoked: true },
      ],
    },
    {
      deviceId: 'pc-2',
      deviceName: 'Revoked-PC',
      clientVersion: '0.1.0',
      protocolVersion: 1,
      createdAt: 100,
      lastSeenAt: 200,
      online: false,
      revoked: true,
      authorizedSources: [],
    },
  ];
  assert.deepEqual(getSelectableDevices(devs).map((d) => d.deviceId), ['pc-1']);
  assert.deepEqual(getSelectableSourcesForDevice(devs[0]).map((s) => s.sourceId), ['s-ok']);

  assert.equal(DEFAULT_PCBACKUP_RETENTION_POLICY.mode, 'off');

  const pcbLiveHtml = renderToStaticMarkup(React.createElement(PcBackupWorkbench));
  assertNoDemoComparisonCopy(pcbLiveHtml, 'PcBackupWorkbench');
  assert.ok(pcbLiveHtml.includes('data-testid="pcbackup-companion-release-box"'));
  assert.ok(pcbLiveHtml.includes('data-testid="pcbackup-devices-panel"'));
  assert.ok(!pcbLiveHtml.includes('X-PCBackup-Companion-Token'));
  assert.equal(hasActivePcBackupJobs([]), false);
  assert.equal(hasActivePcBackupJobs([{ status: 'transferring', phase: 'queued' }]), true);
  assert.equal(hasActivePcBackupJobs([{ status: 'confirming', phase: 'confirming' }]), true);
  assert.equal(hasActivePcBackupJobs([{ status: 'error', phase: 'scanning' }]), true);
  assert.equal(
    hasActivePcBackupJobs([{ status: 'completed', phase: 'hashing' }]),
    true,
  );
  assert.equal(
    hasActivePcBackupJobs([
      { status: 'completed', phase: 'queued', pendingCommand: { status: 'dispatched' } },
    ]),
    true,
  );
  assert.equal(
    hasActivePcBackupJobs([
      { status: 'completed', phase: 'queued', pendingCommand: { status: 'acknowledged' } },
    ]),
    true,
  );
  assert.equal(
    hasActivePcBackupJobs([
      { status: 'completed', phase: 'queued', pendingCommand: { status: 'running' } },
    ]),
    true,
  );
  assert.equal(
    hasActivePcBackupJobs([
      { status: 'completed', phase: 'completed', pendingCommand: { status: 'completed' } },
      { status: 'paused', phase: 'paused', pendingCommand: null },
      { status: 'completed', phase: 'completed_with_warnings', pendingCommand: null },
      { status: 'error', phase: 'queued', pendingCommand: null },
    ]),
    false,
  );
});

test('Routing, workbench client context, Shadow DOM isolation, QR matrix, and independent plugin closures', async () => {
  assert.equal(formatBackendUnavailableMessage('拉取镜像').includes('无法执行'), true);

  const { PLUGIN_SESSION_HEADER_MAP } = await import('./workbenchClient');
  const makeDoc = (tags: Record<string, string>) => ({ querySelector: (s: string) => { const m = s.match(/meta\[name="([^"]+)"\]/); return m && m[1] in tags ? { content: tags[m[1]] } : null; } }) as unknown as Document;
  const winCtx = resolveWorkbenchRuntimeContext('115sync', makeDoc({ 'plugin-base-path': '__COMMUNITY_BASE_PATH__', 'plugin-market-path': '__PLUGIN_MARKET_PATH__', 'csrf-token': 'c1', 'session-token': 's1' }), { pathname: '/C:/plugin/u10001/115sync/index.html' });
  assert.equal(winCtx?.basePath, '/plugin/u10001/115sync');
  const prevWin = (globalThis as { window?: unknown }).window;
  (globalThis as { window?: unknown }).window = {
    location: { pathname: '/C:/plugin/10001/xmhubdockerctl/index.html', protocol: 'file:' },
    __MICRO_APP_ENVIRONMENT__: true,
    __MICRO_APP_PUBLIC_PATH__: 'https://192.168.31.10:443/plugin/10001/xmhubdockerctl/',
  };
  const { WorkbenchShell, isStandaloneWorkbenchDocument, resolveWorkbenchBrandIconUrl } = await import('../workbenches/WorkbenchShell');
  const makeStandDoc = (metaName: string, rootAttr: string, includeHubEngine = false) =>
    ({
      querySelector: (s: string) => {
        if (includeHubEngine && s === 'meta[name="hub-ui-engine"]') return { content: 'react-hyperglass' };
        if (s === `meta[name="${metaName}"]`) return { content: 'react-hyperglass' };
        if (s === rootAttr) return {};
        return null;
      },
    }) as unknown as Document;
  assert.equal(isStandaloneWorkbenchDocument(makeStandDoc('plugin-ui-engine', '[data-workbench-root]')), true);
  assert.equal(isStandaloneWorkbenchDocument(makeStandDoc('m5c-ui-engine', '[data-m5c-workbench-root]')), true);
  assert.equal(isStandaloneWorkbenchDocument(makeStandDoc('plugin-ui-engine', '[data-workbench-root]', true)), false);
  try {
    const projCtx = resolveWorkbenchRuntimeContext(
      'dockerctl',
      makeDoc({ 'plugin-base-path': '__COMMUNITY_BASE_PATH__', 'plugin-market-path': '/plugin/10001/pluginhub/', 'csrf-token': 'c2', 'session-token': 's2' }),
      { pathname: '/C:/plugin/10001/xmhubdockerctl/index.html' },
    );
    assert.equal(projCtx?.basePath, '/plugin/10001/xmhubdockerctl');
    assert.equal(projCtx?.marketPath, '/plugin/10001/pluginhub/');
    assert.equal(projCtx?.assetBase, 'https://192.168.31.10/plugin/10001/xmhubdockerctl/');
    const deskDirectHtml = renderToStaticMarkup(
      React.createElement(WorkbenchShell, {
        meta: { pluginId: 'dockerctl', label: 'Docker 容器管理', subtitle: '测试', icon: 'docker-box', port: 9302 },
        children: React.createElement('div', null, 'body'),
      }),
    );
    assert.ok(!deskDirectHtml.includes('data-testid="workbench-return-market-btn"'));
    assert.ok(
      deskDirectHtml.includes('<img class="hg-brand-logo" src="https://192.168.31.10/plugin/10001/xmhubdockerctl/icon.svg"') &&
        !deskDirectHtml.includes('<span class="hg-brand-logo"'),
    );
    (globalThis as { window?: unknown }).window = {
      location: { pathname: '/plugin/10001/xmhubdockerctl/index.html', protocol: 'https:' },
    };
    const mobileDirectHtml = renderToStaticMarkup(
      React.createElement(WorkbenchShell, {
        meta: { pluginId: 'dockerctl', label: 'Docker 容器管理', subtitle: '测试', icon: 'docker-box', port: 9302 },
        children: React.createElement('div', null, 'body'),
      }),
    );
    assert.ok(mobileDirectHtml.includes('data-testid="workbench-return-market-btn"'));
    assert.ok(
      mobileDirectHtml.includes('<img class="hg-brand-logo" src="/plugin/10001/xmhubdockerctl/icon.svg"') &&
        !mobileDirectHtml.includes('<span class="hg-brand-logo"'),
    );
  } finally {
    if (prevWin === undefined) {
      delete (globalThis as { window?: unknown }).window;
    } else {
      (globalThis as { window?: unknown }).window = prevWin;
    }
  }
  assert.equal(resolveWorkbenchBrandIconUrl('motrix'), './icon.png');
  assert.equal(resolveWorkbenchBrandIconUrl('dockerctl'), './icon.svg');
  assert.equal(resolveWorkbenchRuntimeContext('pcbackup', makeDoc({ 'plugin-base-path': '/apps/../etc' }), { pathname: '/' }), null);
  assert.equal(resolveWorkbenchRuntimeContext('pcbackup', makeDoc({ 'plugin-base-path': '//evil.example/a' }), { pathname: '/' }), null);
  assert.equal(Object.keys(PLUGIN_SESSION_HEADER_MAP).length, 8);

  try {
    setInlineWorkbenchRuntimeContext('dockerctl', { pluginId: 'dockerctl', basePath: '/plugin/10001/pluginhub/apps/dockerctl/', marketPath: '/plugin/10001/pluginhub/', sessionToken: 's', csrfToken: 'c', sessionHeaderName: 'X-Dockerctl-Session', assetBase: 'https://127.0.0.1:24443/plugin/10001/pluginhub/' });
    const res = resolveWorkbenchRuntimeContext('dockerctl');
    assert.equal(buildEndpointUrl(res!.basePath, '/api/overview', res!.assetBase), 'https://127.0.0.1:24443/plugin/10001/pluginhub/apps/dockerctl/api/overview');
  } finally {
    setInlineWorkbenchRuntimeContext('dockerctl', null);
  }

  const { encodeQrMatrix } = await import('./qrSvg');
  const { createHash } = await import('node:crypto');
  assert.equal(encodeQrMatrix(''), null);
  const qr = encodeQrMatrix('https://qrcodeapi.115.com/api/1.0/web/1.0/token?uid=demo-2026');
  assert.ok(qr && qr.length >= 21);
  assert.equal(createHash('sha256').update(qr.map((r) => r.map(Number).join('')).join('\n')).digest('hex'), '41b8151336da64146ec72b1c1c4b2f0fb2199caad3b828f9d1cbcf32a2c365ef');
  const utf8Qr = encodeQrMatrix('小米NAS-登录二维码');
  assert.ok(utf8Qr && utf8Qr.length >= 21 && utf8Qr.every((row) => row.length === utf8Qr.length));
  assert.equal(encodeQrMatrix('中'.repeat(72)), null);

  // Picker portal target resolution & WorkbenchShell static markup rendering
  const fakeShell = {} as Element;
  const fakeBody = {} as HTMLElement;
  assert.equal(
    resolvePickerPortalTarget({
      closest: (sel: string) => (sel === '.hg-app-shell' ? fakeShell : null),
      ownerDocument: { body: fakeBody },
    }),
    fakeShell,
  );
  assert.equal(
    resolvePickerPortalTarget({
      closest: () => null,
      ownerDocument: { body: fakeBody },
    }),
    fakeBody,
  );

  const curDir = path.dirname(fileURLToPath(import.meta.url));
  const appSrc = fs.readFileSync(path.resolve(curDir, '../App.tsx'), 'utf8');
  const mainSrc = fs.readFileSync(path.resolve(curDir, '../main.tsx'), 'utf8');
  for (const src of [mainSrc, appSrc]) {
    assert.ok(!src.includes('DeviceManagerApp') && !src.includes('/workbenches/'));
  }
  assert.ok(appSrc.includes('id="lanLogoutBtn"') && appSrc.includes("hubUrl('api/auth/logout')"));

  for (const [pluginId, expectedIcon] of [
    ['webdav', 'icon.svg'],
    ['motrix', 'icon.png'],
  ] as const) {
    const html = renderToStaticMarkup(React.createElement(WorkbenchShell, {
      meta: { pluginId, label: pluginId, icon: 'plugin-backup', port: 18120 },
      onReturn: () => undefined,
      children: null,
    }));
    assert.ok(html.includes('data-testid="workbench-return-market-btn"') && !html.includes('workbench-switcher'));
    assert.ok(
      html.includes(`<img class="hg-brand-logo" src="./${expectedIcon}"`) &&
        !html.includes('<span class="hg-brand-logo"'),
    );
  }
});

test('NVR fullscreen window shortcut helper handles Shadow DOM retargeting, composing, and key repeat', async () => {
  const { hasMatchingElementInPath, resolveNvrFullscreenWindowShortcut } = await import(
    '../workbenches/nvr/NvrPlayerControls'
  );
  const makeNode = (tokens: string[]) => ({
    matches: (selector: string) =>
      selector
        .split(',')
        .map((part) => part.trim())
        .some((part) => {
          if (part === 'button:not(.nvr-fs-backdrop)') {
            return tokens.includes('button') && !tokens.includes('.nvr-fs-backdrop');
          }
          return tokens.includes(part);
        }),
  });
  const shadowHost = {
    matches: () => false,
    closest: () => null,
  } as unknown as EventTarget;

  // Retargeted input / contenteditable inside Shadow DOM ignored even when controls are hidden
  const inputEvent = {
    key: ' ',
    target: shadowHost,
    composedPath: () => [makeNode(['input']) as unknown as EventTarget, shadowHost],
  };
  assert.equal(hasMatchingElementInPath(inputEvent, 'input'), true);
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(inputEvent, { shown: false, hasScrubber: true, muteDisabled: false }),
    { kind: 'ignore' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      {
        key: 'm',
        target: shadowHost,
        composedPath: () => [makeNode(['[contenteditable="true"]']) as unknown as EventTarget, shadowHost],
      },
      { shown: false, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'ignore' },
  );

  // Internal interactive controls exempted while controls are shown
  for (const token of ['.nvr-fs-center-btn', '.nvr-player-bar', '.nvr-speed-menu']) {
    const tokens = token === '.nvr-fs-center-btn' ? ['button', token] : [token];
    assert.deepEqual(
      resolveNvrFullscreenWindowShortcut(
        {
          key: ' ',
          target: shadowHost,
          composedPath: () => [makeNode(tokens) as unknown as EventTarget, shadowHost],
        },
        { shown: true, hasScrubber: true, muteDisabled: false },
      ),
      { kind: 'ignore' },
    );
  }

  // Backdrop inside Shadow DOM is excluded from button exemption and handles shortcuts
  const backdropPath = () => [makeNode(['button', '.nvr-fs-backdrop']) as unknown as EventTarget, shadowHost];
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: ' ', target: shadowHost, composedPath: backdropPath },
      { shown: true, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'toggle-play' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'm', target: shadowHost, composedPath: backdropPath },
      { shown: true, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'toggle-mute' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'ArrowLeft', target: shadowHost, composedPath: backdropPath },
      { shown: true, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'seek-delta', deltaSec: -5 },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'ArrowRight', target: shadowHost, composedPath: backdropPath },
      { shown: true, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'seek-delta', deltaSec: 5 },
  );

  // Composing events ignored; repeat suppressed on Space/M but allowed on arrows
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: ' ', isComposing: true, target: shadowHost, composedPath: backdropPath },
      { shown: false, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'ignore' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: ' ', repeat: true, target: shadowHost, composedPath: backdropPath },
      { shown: false, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'consume-repeat' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'M', repeat: true, target: shadowHost, composedPath: backdropPath },
      { shown: false, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'consume-repeat' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'ArrowRight', repeat: true, target: shadowHost, composedPath: backdropPath },
      { shown: false, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'seek-delta', deltaSec: 5 },
  );

  // Modifier keys and arrow keys without valid scrubber duration are ignored
  for (const mod of [{ altKey: true }, { ctrlKey: true }, { metaKey: true }]) {
    assert.deepEqual(
      resolveNvrFullscreenWindowShortcut(
        { key: 'ArrowLeft', ...mod, target: shadowHost, composedPath: backdropPath },
        { shown: false, hasScrubber: true, muteDisabled: false },
      ),
      { kind: 'ignore' },
    );
  }
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'ArrowLeft', target: shadowHost, composedPath: backdropPath },
      { shown: false, hasScrubber: false, muteDisabled: false },
    ),
    { kind: 'ignore' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'ArrowRight', target: shadowHost, composedPath: backdropPath },
      { shown: false, hasScrubber: false, muteDisabled: false },
    ),
    { kind: 'ignore' },
  );

  // Fallback when composedPath is absent uses target.closest(...)
  const lightInputTarget = {
    closest: (selector: string) => (selector.includes('input') ? {} : null),
  } as unknown as EventTarget;
  assert.equal(hasMatchingElementInPath({ target: lightInputTarget }, 'input'), true);
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: ' ', target: lightInputTarget },
      { shown: false, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'ignore' },
  );
});

test('Xiaomi login presentation preserves the real MiCloud modal and supports caller-owned panels', () => {
  const noop = () => {};
  const mc = renderToStaticMarkup(React.createElement(AccountLoginModal, {
    isOpen: true, reloginAccount: null, onClose: noop, onSuccess: noop,
  }));
  assert.match(mc, /data-testid="mcb-login-dialog"/);
  assert.match(mc, /role="tablist" aria-label="登录方式"/);
  assert.match(mc, /扫码登录/);
  assert.match(mc, /账号密码/);
  assert.match(mc, /导入登录凭据/);
  assert.match(mc, /跳转登录/);
  assert.match(mc, /data-testid="mcb-qr-refresh-btn"/);
  assert.match(mc, /暂未获取到二维码/);

  const common = renderToStaticMarkup(React.createElement(XiaomiAccountLoginModal, {
    isOpen: true, modalId: 'example-login', title: '示例授权',
    error: '操作暂时失败', errorSequence: 1, errorTestId: 'example-error',
    onClose: noop, cancelDisabled: true,
    tabs: [{ id: 'qr', label: '扫码' }], tab: 'qr', onTabChange: noop,
    actions: React.createElement('button', { type: 'button' }, '重试'),
    children: React.createElement(XiaomiLoginQrPanel, {
      image: 'data:image/png;base64,AA==', placeholder: '加载中',
      statusBadge: '等待授权中',
      statusMessage: '示例操作说明', children: React.createElement('p', null, '示例操作'),
    }),
  }));
  assert.match(common, /role="alert"[^>]*data-testid="example-error"/);
  assert.match(common, /操作暂时失败/);
  assert.match(common, /disabled="">取消<\/button>/);
  assert.match(common, /alt="小米账号登录二维码"/);
  assert.match(common, /class="xiaomi-login-status-pill" role="status">等待授权中<\/span>/);
  assert.match(common, /示例操作/);
  assert.doesNotMatch(common, /role="tablist"|加载中|账号密码|导入登录凭据/);

  // Redirect panel: idle hides waiting badge, fallback details, and link; active shows collapsed details.
  const idleRedirect = renderToStaticMarkup(React.createElement(XiaomiLoginRedirectPanel, {
    loginUrl: '', flowKey: '', statusBadge: '等待授权中', completionVerb: '绑定', testIdPrefix: 'demo',
  }));
  assert.match(idleRedirect, /本页面会自动完成绑定/);
  assert.doesNotMatch(idleRedirect, /等待授权中|没有弹出窗口|<details|demo-auth-link-code|demo-copy-auth-link|demo-open-auth-tab/);

  const activeRedirect = renderToStaticMarkup(React.createElement(XiaomiLoginRedirectPanel, {
    loginUrl: 'https://account.xiaomi.com/pass/serviceLogin?sid=mijia',
    flowKey: 'flow-1',
    statusBadge: '等待授权中',
    completionVerb: '登录',
    testIdPrefix: 'demo',
  }));
  assert.match(activeRedirect, /class="xiaomi-login-status-pill" role="status">等待授权中<\/span>/);
  assert.match(activeRedirect, /<details[^>]*data-testid="demo-redirect-fallback">/);
  assert.doesNotMatch(activeRedirect, /<details[^>]*open=/);
  assert.doesNotMatch(activeRedirect, /demo-redirect-channel-notice/);
  assert.match(activeRedirect, /没有弹出窗口？点击查看解决方案/);
  assert.match(activeRedirect, /若无法弹出授权窗口，可尝试在新标签页中打开或手动复制链接后访问。/);
  assert.match(activeRedirect, /data-testid="demo-auth-link-code"[^>]*>https:\/\/account\.xiaomi\.com\/pass\/serviceLogin\?sid=mijia<\/code>/);
  assert.match(activeRedirect, /data-testid="demo-open-auth-tab"[^>]*>在新标签页打开<\/a>/);
  assert.match(activeRedirect, /data-testid="demo-copy-auth-link"[^>]*>复制链接<\/button>/);

  // Desktop APP auto-expands fallback details and renders yellow desktop warning box.
  const desktopRedirect = renderToStaticMarkup(React.createElement(XiaomiLoginRedirectPanel, {
    loginUrl: 'https://account.xiaomi.com/pass/serviceLogin?sid=mijia',
    flowKey: 'flow-d',
    statusBadge: '等待授权中',
    completionVerb: '登录',
    testIdPrefix: 'demo',
    hostChannel: 'desktop_micro_app',
  }));
  assert.match(desktopRedirect, /<details[^>]*open=""[^>]*data-testid="demo-redirect-fallback"/);
  assert.match(desktopRedirect, /class="hg-modal-warn-box xiaomi-login-warn-box" role="note" data-testid="demo-redirect-channel-notice"/);
  assert.match(desktopRedirect, /在新标签页打开小米账号官方授权页/);
  assert.match(desktopRedirect, /如果新标签页没有打开/);
  assert.doesNotMatch(desktopRedirect, /独立窗口|弹出窗口|授权窗口/);

  // Mobile APP auto-expands fallback details and renders two-paragraph yellow guidance box.
  const mobileRedirect = renderToStaticMarkup(React.createElement(XiaomiLoginRedirectPanel, {
    loginUrl: 'https://account.xiaomi.com/pass/serviceLogin?sid=mijia',
    flowKey: 'flow-m',
    statusBadge: '等待授权中',
    completionVerb: '绑定',
    testIdPrefix: 'demo',
    hostChannel: 'mobile_app_webview',
  }));
  assert.match(mobileRedirect, /<details[^>]*open=""[^>]*data-testid="demo-redirect-fallback"/);
  assert.match(mobileRedirect, /class="hg-modal-warn-box xiaomi-login-warn-box" role="note" data-testid="demo-redirect-channel-notice"/);
  assert.match(mobileRedirect, /检测到当前环境为手机端APP，请点击下方“在新标签页打开”按钮进行下一步。若多次尝试无效，请手动复制链接到浏览器中访问。/);
  assert.match(mobileRedirect, /请注意，若成功跳转并授权，在最后一步“登录成功”界面，点击“确定”按钮后会跳转到小米账号管理页面。/);

  // Tab order places 跳转登录 as the 3rd option.
  assert.deepEqual(XIAOMI_LOGIN_TABS.map(t => t.id), ['qr', 'password', 'redirect', 'import']);

  // Reserved popup severs opener before navigating and closes cleanly on failure.
  let closed = false;
  let replacedWith = '';
  const fakePopup: { opener?: unknown; closed: boolean; location: { replace: (u: string) => void }; close: () => void } = {
    opener: { parent: true },
    closed: false,
    location: { replace: (u: string) => { replacedWith = u; } },
    close: () => { closed = true; fakePopup.closed = true; },
  };
  const reserved = reserveXiaomiAuthPopup({
    screenX: 100, screenY: 50, outerWidth: 1200, outerHeight: 800,
    open: () => fakePopup,
  });
  assert.ok(reserved);
  assert.equal(navigateReservedXiaomiAuthPopup(reserved, 'https://evil.example/'), false);
  assert.equal(replacedWith, '');
  assert.equal(navigateReservedXiaomiAuthPopup(reserved, 'https://account.xiaomi.com/pass/serviceLogin?sid=mijia'), true);
  assert.equal(fakePopup.opener, null);
  assert.equal(replacedWith, 'https://account.xiaomi.com/pass/serviceLogin?sid=mijia');
  closeReservedXiaomiAuthPopup(reserved);
  assert.equal(closed, true);

  // Browser popups with a document must navigate via no-referrer meta + anchor
  // click instead of location.replace so the opener Referer never leaks.
  const headNodes: Array<Record<string, unknown>> = [];
  const bodyNodes: Array<Record<string, unknown>> = [];
  let docPopupReplaced = '';
  let anchorClicks = 0;
  const browserPopup = {
    opener: {} as unknown,
    closed: false,
    document: {
      head: { appendChild: (node: unknown) => { headNodes.push(node as Record<string, unknown>); } },
      body: { appendChild: (node: unknown) => { bodyNodes.push(node as Record<string, unknown>); } },
      createElement: (tag: string) => {
        const el: Record<string, unknown> = { tag };
        if (tag === 'a') {
          el.click = () => { anchorClicks += 1; };
        }
        return el;
      },
    },
    location: { replace: (url: string) => { docPopupReplaced = url; } },
    close: () => { browserPopup.closed = true; },
  };
  assert.equal(navigateReservedXiaomiAuthPopup(browserPopup, 'https://evil.example/'), false);
  assert.equal(headNodes.length, 0);
  assert.equal(bodyNodes.length, 0);
  assert.equal(docPopupReplaced, '');
  assert.equal(
    navigateReservedXiaomiAuthPopup(browserPopup, 'https://ak.account.xiaomi.com/longPolling/login?ticket=lp_test'),
    true,
  );
  assert.equal(browserPopup.opener, null);
  assert.equal(docPopupReplaced, '');
  assert.equal(anchorClicks, 1);
  assert.deepEqual(headNodes, [{ tag: 'meta', name: 'referrer', content: 'no-referrer' }]);
  assert.equal(bodyNodes.length, 1);
  assert.equal(bodyNodes[0].tag, 'a');
  assert.equal(bodyNodes[0].href, 'https://ak.account.xiaomi.com/longPolling/login?ticket=lp_test');
  assert.equal(bodyNodes[0].rel, 'noreferrer');
  assert.equal(bodyNodes[0].referrerPolicy, 'no-referrer');

  // Shared password & import panels render caller prefixes consistently.
  const pwHtml = renderToStaticMarkup(React.createElement(XiaomiLoginPasswordPanel, {
    testIdPrefix: 'demo', busy: false, passwordHint: '提示', accountInput: '', passwordInput: '',
    pwFlowId: '', captchaUrl: '', captchaCode: '', captchaRefreshing: false,
    onAccountChange: noop, onPasswordChange: noop, onCaptchaCodeChange: noop,
    onCaptchaRefresh: noop, onKeyDown: noop,
    twofaChannel: null, twofaTarget: '', twofaDevices: [], twofaOptions: [],
    twofaSent: false, twofaPushStatus: '', twofaCode: '', waitSec: 0, completionVerb: '登录',
    onTwofaOptionBrowse: noop, onTwofaCodeChange: noop, onTwofaResend: noop,
  }));
  assert.match(pwHtml, /data-testid="demo-pw-account-input"/);
  const impHtml = renderToStaticMarkup(React.createElement(XiaomiLoginImportPanel, {
    testIdPrefix: 'demo', curlPlaceholder: 'curl', manualHint: 'hint',
    curlText: '', manualUid: '', manualPassToken: '', manualDeviceId: '',
    onCurlChange: noop, onUidChange: noop, onDeviceIdChange: noop, onPassTokenChange: noop,
  }));
  assert.match(impHtml, /data-testid="demo-import-curl-input"/);
  assert.equal(XIAOMI_LOGIN_TABS.length, 4);
});

test('openXiaomiAuthTab, copyTextToClipboard, and selectElementText handle restricted hosts safely', async () => {
  // openXiaomiAuthTab: valid URL appends, clicks, removes via removeChild; invalid URL is rejected.
  const appended: Array<Record<string, unknown>> = [];
  const removed: Array<Record<string, unknown>> = [];
  let tabClicks = 0;
  const fakeAnchorDoc = {
    body: {
      appendChild: (node: unknown) => { appended.push(node as Record<string, unknown>); },
      removeChild: (node: unknown) => { removed.push(node as Record<string, unknown>); },
    },
    createElement: (tag: string) => {
      const el: Record<string, unknown> = { tag, style: {} };
      if (tag === 'a') {
        el.click = () => { tabClicks += 1; };
      }
      return el;
    },
  };
  assert.equal(openXiaomiAuthTab('https://evil.example/auth', fakeAnchorDoc), false);
  assert.equal(appended.length, 0);
  assert.equal(openXiaomiAuthTab('https://ak.account.xiaomi.com/longPolling/login?ticket=lp_1', fakeAnchorDoc), true);
  assert.equal(tabClicks, 1);
  assert.equal(appended.length, 1);
  assert.equal(removed.length, 1);
  assert.equal(appended[0].target, '_blank');
  assert.equal(appended[0].rel, 'noopener noreferrer');
  assert.equal(appended[0].referrerPolicy, 'no-referrer');

  // copyTextToClipboard: Async Clipboard success short-circuits fallback.
  let asyncCopied = '';
  assert.equal(await copyTextToClipboard('https://account.xiaomi.com/a', {
    navigator: { clipboard: { writeText: async (v) => { asyncCopied = v; } } },
  }), true);
  assert.equal(asyncCopied, 'https://account.xiaomi.com/a');

  // By default the fallback restores focus only on success.
  let restoredCalls = 0;
  const makeCopyDoc = (execOk: boolean) => {
    const bodyNodes: unknown[] = [];
    const removedNodes: unknown[] = [];
    let selectedRange: [number, number] | null = null;
    const doc = {
      activeElement: { isConnected: true, focus: () => { restoredCalls += 1; } },
      body: {
        appendChild: (node: unknown) => { bodyNodes.push(node); },
        removeChild: (node: unknown) => { removedNodes.push(node); },
      },
      createElement: () => ({
        value: '',
        style: {},
        setAttribute: () => {},
        select: () => {},
        setSelectionRange: (s: number, e: number) => { selectedRange = [s, e]; },
      }),
      execCommand: (cmd: string) => cmd === 'copy' && execOk,
    };
    return { doc, bodyNodes, removedNodes, getRange: () => selectedRange };
  };
  const okFb = makeCopyDoc(true);
  assert.equal(await copyTextToClipboard('hello', {
    navigator: { clipboard: { writeText: async () => { throw new Error('denied'); } } },
    document: okFb.doc,
  }), true);
  assert.equal(okFb.bodyNodes.length, 1);
  assert.equal(okFb.removedNodes.length, 1);
  assert.deepEqual(okFb.getRange(), [0, 5]);
  assert.equal(restoredCalls, 1);

  const failFb = makeCopyDoc(false);
  assert.equal(await copyTextToClipboard('hello', {
    navigator: { clipboard: { writeText: async () => { throw new Error('denied'); } } },
    document: failFb.doc,
  }), false);
  assert.equal(failFb.removedNodes.length, 1);
  assert.equal(restoredCalls, 1, 'failed copy must not steal focus before caller selects URL');

  // selectElementText: prefers ShadowRoot.getSelection() and falls back to setBaseAndExtent.
  let selectedContents: unknown = null;
  let extentArgs: unknown[] | null = null;
  let shadowSelUsed = false;
  let windowSelUsed = false;
  const shadowNode = {
    childNodes: { length: 1 },
    ownerDocument: { createRange: () => ({ selectNodeContents: (n: unknown) => { selectedContents = n; } }) },
    getRootNode: () => ({
      getSelection: () => {
        shadowSelUsed = true;
        return {
          removeAllRanges: () => {},
          addRange: () => {},
          toString: () => '',
          setBaseAndExtent: (...args: unknown[]) => { extentArgs = args; },
        };
      },
    }),
  };
  assert.equal(selectElementText(shadowNode, {
    window: { getSelection: () => { windowSelUsed = true; return null; } },
  }), true);
  assert.equal(shadowSelUsed, true);
  assert.equal(windowSelUsed, false);
  assert.equal(selectedContents, shadowNode);
  assert.deepEqual(extentArgs, [shadowNode, 0, shadowNode, 1]);
});

test('Xiaomi login CAPTCHA fallback is accessible and Enter respects IME and repetition', () => {
  const noop = () => {};
  const captcha = renderToStaticMarkup(React.createElement(XiaomiLoginCaptchaField, {
    image: '', code: '', busy: false, refreshing: false,
    onRefresh: noop, onCodeChange: noop, onKeyDown: noop,
  }));
  assert.match(captcha, /aria-label="点击重试获取图形验证码"[^>]*>/);
  assert.match(captcha, /aria-label="图形验证码"[^>]*disabled=""/);
  const key = (extra: Record<string, unknown> = {}) => {
    let prevented = false;
    const accepted = acceptLoginEnter({
      key: 'Enter', defaultPrevented: false,
      nativeEvent: { isComposing: false, keyCode: 13 },
      preventDefault: () => { prevented = true; }, ...extra,
    } as React.KeyboardEvent<HTMLInputElement>);
    return { accepted, prevented };
  };
  assert.deepEqual(key(), { accepted: true, prevented: true });
  assert.deepEqual(key({ repeat: true }), { accepted: false, prevented: true });
  assert.deepEqual(key({ nativeEvent: { isComposing: true, keyCode: 13 } }), { accepted: false, prevented: false });
  assert.deepEqual(key({ nativeEvent: { isComposing: false, keyCode: 229 } }), { accepted: false, prevented: false });
});

test('XiaomiLoginPasswordPanel 2FA label and CAPTCHA accessible names satisfy WCAG labeling rules for both plugins', () => {
  const noop = () => {};
  const escapeRegExp = (value: string) => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const basePasswordPanelProps = {
    busy: false,
    passwordHint: '密码仅用于向小米官方发起登录。',
    accountInput: '',
    passwordInput: '',
    pwFlowId: '',
    captchaUrl: '',
    captchaCode: '',
    captchaRefreshing: false,
    onAccountChange: noop,
    onPasswordChange: noop,
    onCaptchaCodeChange: noop,
    onCaptchaRefresh: noop,
    onKeyDown: noop,
    twofaChannel: null as 'phone' | null,
    twofaTarget: '138****0000',
    twofaDevices: [] as string[],
    twofaOptions: [] as Array<{ channel: 'phone'; label: string }>,
    twofaSent: false,
    twofaPushStatus: '',
    twofaCode: '',
    waitSec: 0,
    completionVerb: '登录' as const,
    onTwofaOptionBrowse: noop,
    onTwofaCodeChange: noop,
    onTwofaResend: noop,
  };

  for (const testIdPrefix of ['mcb', 'sl'] as const) {
    const twofaReady = renderToStaticMarkup(React.createElement(XiaomiLoginPasswordPanel, {
      ...basePasswordPanelProps,
      testIdPrefix,
      twofaChannel: 'phone',
      twofaSent: true,
      waitSec: 0,
    }));
    assert.match(twofaReady, /<div class="xiaomi-login-field"><label for="([^"]+)" class="xiaomi-login-label">二次验证码<\/label>/);
    assert.doesNotMatch(twofaReady, /<label class="xiaomi-login-field">[\s\S]*二次验证码/);
    const twofaLabelMatch = twofaReady.match(/<label for="([^"]+)" class="xiaomi-login-label">二次验证码<\/label>/);
    assert.ok(twofaLabelMatch, `${testIdPrefix}: 2FA field should render an explicit label for 二次验证码`);
    const twofaId = twofaLabelMatch[1];
    assert.match(twofaReady, new RegExp(`<input[^>]*\\bid="${escapeRegExp(twofaId)}"[^>]*data-testid="${testIdPrefix}-2fa-input"`));
    assert.match(twofaReady, new RegExp(`</label><div class="xiaomi-login-twofa-row">[\\s\\S]*data-testid="${testIdPrefix}-2fa-resend-btn"[^>]*>重新发送</button>`));

    const twofaCountdown = renderToStaticMarkup(React.createElement(XiaomiLoginPasswordPanel, {
      ...basePasswordPanelProps,
      testIdPrefix,
      twofaChannel: 'phone',
      twofaSent: true,
      twofaCode: '123456',
      waitSec: 42,
    }));
    assert.match(twofaCountdown, new RegExp(`</label><div class="xiaomi-login-twofa-row">[\\s\\S]*data-testid="${testIdPrefix}-2fa-resend-btn"[^>]*>42 秒后可重发</button>`));

    const loadedCaptcha = renderToStaticMarkup(React.createElement(XiaomiLoginPasswordPanel, {
      ...basePasswordPanelProps,
      testIdPrefix,
      pwFlowId: 'flow-captcha',
      captchaUrl: 'data:image/png;base64,AA==',
    }));
    const captchaLabelMatch = loadedCaptcha.match(/<label for="([^"]+)" class="xiaomi-login-label">图形验证码<\/label>/);
    assert.ok(captchaLabelMatch, `${testIdPrefix}: CAPTCHA field should render an explicit label for 图形验证码`);
    const captchaId = captchaLabelMatch[1];
    assert.match(loadedCaptcha, new RegExp(`<input[^>]*\\bid="${escapeRegExp(captchaId)}"[^>]*data-testid="${testIdPrefix}-captcha-input"`));
    const loadedBtnMatch = loadedCaptcha.match(new RegExp(`<button[^>]*data-testid="${testIdPrefix}-captcha-refresh-btn"[^>]*>`));
    assert.ok(loadedBtnMatch, `${testIdPrefix}: CAPTCHA refresh button should render`);
    assert.doesNotMatch(loadedBtnMatch[0], /\baria-label=/, `${testIdPrefix}: loaded CAPTCHA button should not override image alt text with aria-label`);
    assert.match(loadedCaptcha, /<img class="xiaomi-login-captcha-img"[^>]*alt="图形验证码图片，点击刷新"/);

    const refreshingCaptcha = renderToStaticMarkup(React.createElement(XiaomiLoginPasswordPanel, {
      ...basePasswordPanelProps,
      testIdPrefix,
      busy: true,
      pwFlowId: 'flow-captcha',
      captchaUrl: '',
      captchaRefreshing: true,
    }));
    assert.match(refreshingCaptcha, new RegExp(`aria-label="刷新中…正在获取图形验证码"[^>]*data-testid="${testIdPrefix}-captcha-refresh-btn"[^>]*><span>刷新中…</span></button>`));
    assert.match(refreshingCaptcha, /role="status">正在获取新的图形验证码…<\/p>/);

    const retryCaptcha = renderToStaticMarkup(React.createElement(XiaomiLoginPasswordPanel, {
      ...basePasswordPanelProps,
      testIdPrefix,
      pwFlowId: 'flow-captcha',
      captchaUrl: '',
      captchaRefreshing: false,
    }));
    assert.match(retryCaptcha, new RegExp(`aria-label="点击重试获取图形验证码"[^>]*data-testid="${testIdPrefix}-captcha-refresh-btn"[^>]*><span>点击重试</span></button>`));
  }
});

test('MiCloud login requests reject duplicates and ignore responses from a cancelled opening', () => {
  const gate = new LoginRequestGate();
  const first = gate.begin();
  assert.ok(first);
  assert.equal(gate.begin(), null);
  assert.equal(gate.isCurrent(first), true);
  // Changing the login method, closing the dialog or discarding a flow aborts
  // the pending request; a late result/finally must not affect the new one.
  gate.cancel();
  assert.equal(first.signal.aborted, true);
  const second = gate.begin();
  assert.ok(second);
  assert.equal(gate.isCurrent(first), false);
  assert.equal(gate.finish(first), false);
  assert.equal(gate.begin(), null);
  assert.equal(gate.isCurrent(second), true);
  assert.equal(gate.finish(second), true);
  assert.equal(gate.isCurrent(second), false);
  assert.ok(gate.begin());
  gate.cancel();
});


test('MiCloud QR images are only scannable while polling a live flow', async () => {
  for (const status of ['waiting', 'scanned']) assert.equal(activeQrImage(status, 'old QR'), 'old QR');
  for (const status of ['', 'loading', 'error', 'expired', 'cancelled', 'completed']) {
    assert.equal(activeQrImage(status, 'old QR'), '');
  }
  const missing = await pollQrLoginStatus('gone', async () => {
    throw new MiCloudApiError('会话不存在', 'QR_FLOW_NOT_FOUND', 404);
  });
  assert.equal(missing?.status, 'expired');
  assert.equal(missing?.flowId, 'gone');
  assert.equal(missing?.error, null, 'the active login tab supplies the retry instruction');
  assert.equal(await pollQrLoginStatus('live', async () => {
    throw new MiCloudApiError('网络中断', 'NETWORK_ERROR', 0);
  }), null);
});

test('MiCloud submitted password challenge resets on definitive failure, not retryable errors', () => {
  for (const stage of ['captcha', 'twofa'] as const) {
    for (const [code, status] of [
      ['LOGIN_FAILED', 401], ['LOGIN_FLOW_NOT_FOUND', 404], ['LOGIN_2FA_SEND_FAILED', 502], ['NETWORK_ERROR', 502],
    ] as const) {
      assert.equal(passwordAttemptRecovery(new MiCloudApiError('保留这个错误原因', code, status), stage), 'restart');
    }
    for (const [code, status] of [
      ['LOGIN_FLOW_BUSY', 409], ['LOGIN_INVALID_CODE', 400], ['LOGIN_2FA_WRONG', 400],
    ] as const) {
      assert.equal(passwordAttemptRecovery(new MiCloudApiError('可重试', code, status), stage), 'keep');
    }
  }
});

test('MiCloud login transport failure cannot reuse a possibly consumed CAPTCHA or two-factor ticket', () => {
  for (const [code, status] of [['NETWORK_ERROR', 0], ['TIMEOUT', 0], [null, 502]] as const) {
    const error = new MiCloudApiError('结果未知', code, status);
    assert.equal(passwordAttemptRecovery(error, 'captcha'), 'refresh');
    assert.equal(passwordAttemptRecovery(error, 'twofa'), 'check-account');
  }
});

test('MiCloud history displays recovered interrupted runs clearly', () => {
  assert.deepEqual(runStatusMeta('interrupted'), { label: '运行中断', tone: 'warning' });
  assert.equal(classifyRunStatusBucket({ status: 'interrupted', failedCount: 0 }), 'error');
});

test('MiCloud two-factor push polling and short channel labels handle expiry and transient errors', async () => {
  assert.equal(twofaChannelShortLabel('device_push'), '小米设备');
  assert.equal(twofaChannelShortLabel('device_code'), '小米设备');
  assert.equal(twofaChannelShortLabel('phone'), '手机短信');
  assert.equal(twofaChannelShortLabel('email'), '邮箱');

  const waiting = await pollTwofaPushStatus('flow-1', async () => ({
    flowId: 'flow-1',
    channel: 'device_push',
    status: 'waiting',
    error: null,
    account: null,
  }) as never);
  assert.equal(waiting?.status, 'waiting');

  const expired = await pollTwofaPushStatus('flow-2', async () => {
    throw new MiCloudApiError('expired', 'LOGIN_FLOW_NOT_FOUND', 404);
  });
  assert.equal(expired?.status, 'expired');
  assert.equal(expired?.terminal, true);

  const transient = await pollTwofaPushStatus('flow-3', async () => {
    throw new MiCloudApiError('network', 'NETWORK_ERROR', 0);
  });
  assert.equal(transient, null);
});

test('MiCloud QR and push status requests forward their cancellation signal', async () => {
  const controller = new AbortController();
  const signals: (AbortSignal | undefined)[] = [];
  for (const poll of [pollQrLoginStatus, pollTwofaPushStatus]) {
    await poll('fixture', async (_path, signal) => {
      signals.push(signal);
      throw new MiCloudApiError('network', 'NETWORK_ERROR', 0);
    }, controller.signal);
  }
  assert.deepEqual(signals, [controller.signal, controller.signal]);
});

test('MiCloud login polling is serial and ignores a response that arrives after cancellation', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let resolve: (status: string | null) => void = () => {};
  const signals: AbortSignal[] = [];
  const statuses: string[] = [];
  const cancel = startLoginStatusPolling<string>(
    (signal) => {
      signals.push(signal);
      return new Promise((done) => { resolve = done; });
    },
    (status) => statuses.push(status),
  );
  try {
    t.mock.timers.tick(2000);
    assert.equal(signals.length, 1);
    t.mock.timers.tick(6000);
    assert.equal(signals.length, 1, 'no overlapping status requests while the first is pending');
    resolve('waiting');
    await Promise.resolve();
    assert.deepEqual(statuses, ['waiting']);
    t.mock.timers.tick(1999);
    assert.equal(signals.length, 1);
    t.mock.timers.tick(1);
    assert.equal(signals.length, 2);
    cancel();
    assert.equal(signals[1].aborted, true);
    resolve('completed');
    await Promise.resolve();
    t.mock.timers.tick(10000);
    assert.deepEqual(statuses, ['waiting'], 'late completion must not publish or restart polling');
    assert.equal(signals.length, 2);
  } finally {
    cancel();
  }
});

test('MiCloud a rejected send retains input only when the original sent channel is confirmed', () => {
  const restored = { channel: 'phone' as const, challengeSent: true, sendError: 'New send was rejected' };
  assert.equal(preserveTwofaCodeAfterSelect(restored, 'phone'), true);
  assert.equal(preserveTwofaCodeAfterSelect(restored, null), false);
  assert.equal(preserveTwofaCodeAfterSelect(restored, 'email'), false);
  assert.equal(preserveTwofaCodeAfterSelect({ ...restored, challengeSent: false }, 'phone'), false);
  assert.equal(preserveTwofaCodeAfterSelect({ ...restored, challengeSent: undefined }, 'phone'), false);
  assert.equal(preserveTwofaCodeAfterSelect({ ...restored, sendError: undefined }, 'phone'), false);
});

test('MiCloud resend uses only a bounded, positive server hint', () => {
  assert.equal(twofaResendDeadline(30, 10_000), 40_000);
  for (const wait of [undefined, 0, -1, 0.5, NaN, Infinity, 86401]) {
    assert.equal(twofaResendDeadline(wait, 10_000), 0);
  }
});

test('Shared Xiaomi login flow helpers handle both MiCloudApiError and SongloftApiError consistently', async () => {
  assert.equal(LoginRequestGate, SharedLoginRequestGate);
  assert.equal(startLoginStatusPolling, startSerialPolling);
  assert.equal(passwordAttemptRecovery, sharedPasswordAttemptRecovery);

  const factories = [
    (message: string, code: string | null, status: number) => new MiCloudApiError(message, code, status),
    (message: string, code: string | null, status: number) => new SongloftApiError(message, code, status),
  ];

  assert.equal(isXiaomiLoginApiError(new Error('plain')), false);
  assert.equal(isXiaomiLoginApiError({ code: 'LOGIN_FAILED', status: 401 }), false);

  for (const makeError of factories) {
    assert.equal(isXiaomiLoginApiError(makeError('err', 'LOGIN_FAILED', 401)), true);
    assert.equal(isXiaomiLoginApiError(makeError('err', null, 0)), true);

    for (const stage of ['captcha', 'twofa'] as const) {
      for (const [code, status] of [
        ['LOGIN_FLOW_BUSY', 409],
        ['LOGIN_INVALID_CODE', 400],
        ['LOGIN_2FA_WRONG', 400],
      ] as const) {
        assert.equal(sharedPasswordAttemptRecovery(makeError('retry', code, status), stage), 'keep');
      }
      for (const [code, status] of [
        ['LOGIN_FAILED', 401],
        ['LOGIN_FLOW_NOT_FOUND', 404],
        ['LOGIN_2FA_SEND_FAILED', 502],
      ] as const) {
        assert.equal(sharedPasswordAttemptRecovery(makeError('fatal', code, status), stage), 'restart');
      }
    }

    for (const [code, status] of [['NETWORK_ERROR', 0], ['TIMEOUT', 0], [null, 502]] as const) {
      assert.equal(sharedPasswordAttemptRecovery(makeError('unknown', code, status), 'captcha'), 'refresh');
      assert.equal(sharedPasswordAttemptRecovery(makeError('unknown', code, status), 'twofa'), 'check-account');
    }

    const controller = new AbortController();
    let seenPath = '';
    let seenSignal: AbortSignal | undefined;
    const expired = await sharedPollTwofaPushStatus(
      'flow-expired',
      'auth/password/twofa-status',
      async (reqPath, signal) => {
        seenPath = reqPath;
        seenSignal = signal;
        throw makeError('expired', 'LOGIN_FLOW_NOT_FOUND', 404);
      },
      controller.signal,
    );
    assert.equal(seenPath, 'auth/password/twofa-status?flowId=flow-expired');
    assert.equal(seenSignal, controller.signal);
    assert.equal(expired?.status, 'expired');
    assert.equal(expired?.terminal, true);

    const transient = await sharedPollTwofaPushStatus(
      'flow-net',
      'accounts/login-password/twofa-status',
      async () => {
        throw makeError('network', 'NETWORK_ERROR', 0);
      },
    );
    assert.equal(transient, null);
  }

  assert.equal(sharedPasswordAttemptRecovery(new Error('unexpected'), 'captcha'), 'refresh');
  assert.equal(sharedPasswordAttemptRecovery(new Error('unexpected'), 'twofa'), 'check-account');
});

test('Songloft QR authorization stays in account settings until opened and aligns with shared 4-tab modal', () => {
  const noop = () => {};
  const settings = renderToStaticMarkup(React.createElement(SongloftAccounts, { revision: 0, onRefresh: noop, onLogout: noop }));
  assert.match(settings, /data-testid="sl-bind-account-btn"[^>]*>绑定小米账号/);
  assert.doesNotMatch(settings, /sl-login-dialog|sl-open-auth-link|sl-copy-auth-link|sl-account-list/);
  const boundCache = new Map([
    ['accounts', { data: { accounts: [{ id: '10001', name: '10****01', loggedIn: true }] }, checked: Date.now(), revision: 0 }],
  ]);
  const boundSettings = renderToStaticMarkup(
    React.createElement(
      SongloftReads.Provider,
      { value: boundCache },
      React.createElement(SongloftAccounts, { revision: 0, onRefresh: noop, onLogout: noop }),
    ),
  );
  assert.match(boundSettings, /data-testid="sl-account-list"/);
  assert.match(boundSettings, /data-testid="sl-logout-account-10001"[^>]*>退出登录/);
  assert.match(boundSettings, /data-testid="sl-bind-account-btn"[^>]*>绑定其他账号/);
  const login = { accountId: 'sample', loginUrl: 'https://example.invalid/authorization', qrUrl: '' };
  const html = renderToStaticMarkup(React.createElement(SongloftLoginCode, { login, onInvalid: noop, qrStatus: 'waiting' }));
  assert.match(html, /role="img"[^>]*shape-rendering="crispEdges"/);
  assert.match(html, /class="xiaomi-login-status-pill" role="status">等待授权中<\/span>/);
  assert.match(html, /请使用小米手机「扫一扫」或「设置 → 小米账号」扫码确认/);
  assert.doesNotMatch(html, /等待授权中…|sl-copy-auth-link|sl-open-auth-link|target="_blank"|系统浏览器/);

  const imageOnly = renderToStaticMarkup(React.createElement(SongloftLoginCode, {
    login: { ...login, loginUrl: '', qrUrl: 'data:image/png;base64,AA==' }, onInvalid: noop,
    qrStatus: 'scanned',
  }));
  assert.match(imageOnly, /alt="小米账号登录二维码"/);
  assert.match(imageOnly, /class="xiaomi-login-status-pill" role="status">已扫码，待确认<\/span>/);
  assert.match(imageOnly, /已扫码，请在手机上点击「确认登录」/);
  assert.doesNotMatch(imageOnly, /sl-open-auth-link|sl-copy-auth-link/);

  assert.equal(getXiaomiQrPresentation('waiting').badge, '等待授权中');
  assert.equal(getXiaomiQrPresentation('loading').badge, '');
  assert.equal(getXiaomiQrPresentation('expired').badge, '');

  const opened: Array<{ url: string; target: string; features: string }> = [];
  const fakeWin = {
    screenX: 100, screenY: 50, outerWidth: 1200, outerHeight: 800,
    open: (url: string, target: string, features: string) => {
      opened.push({ url, target, features });
      return null;
    },
  };
  assert.equal(openXiaomiAuthPopup('https://account.xiaomi.com/pass/serviceLogin?sid=mijia', fakeWin), true);
  assert.equal(opened.length, 1);
  assert.equal(opened[0].target, '_blank');
  assert.match(opened[0].features, /popup=yes,width=480,height=680,left=460,top=110,.*noopener,noreferrer/);
  assert.equal(openXiaomiAuthPopup('https://evil.example/pass/serviceLogin', fakeWin), false);
  assert.equal(opened.length, 1);

  const apiErr = new SongloftApiError('会话已过期', 'LOGIN_FLOW_NOT_FOUND', 404);
  assert.equal(apiErr.code, 'LOGIN_FLOW_NOT_FOUND');
  assert.equal(apiErr.status, 404);
  assert.equal(apiErr.name, 'SongloftApiError');
});

test('Songloft cancellation invalidates an old poll immediately and waits for remote settlement once', async () => {
  const { BindingAttempt } = await import('../workbenches/songloft/bindingAttempt');
  for (const reachesServer of [true, false]) {
    let acknowledge!: () => void;
    let calls = 0;
    const flow = new BindingAttempt(id => {
      calls++; assert.equal(id, 'old');
      return new Promise<void>((resolve, reject) => { acknowledge = reachesServer ? resolve : reject; });
    });
    assert.ok(flow.attach('old'));
    const pending = flow.cancel();
    assert.equal(flow.signal.aborted, true);
    assert.equal(flow.cancel(), pending, 'unmount or a late poll cannot submit another cancellation');
    assert.equal(calls, 1);
    acknowledge();
    assert.equal(await pending, reachesServer);
  }
});

test('Songloft abandoned creation cancels its own late QR session, never the next attempt', async () => {
  const { BindingAttempt } = await import('../workbenches/songloft/bindingAttempt');
  const ids: string[] = [];
  const send = async (id: string) => { ids.push(id); };
  const abandoned = new BindingAttempt(send);
  await abandoned.cancel();
  const next = new BindingAttempt(send);
  assert.equal(next.attach('new'), true);
  assert.equal(abandoned.attach('old'), false);
  assert.deepEqual(ids, ['old']);
  assert.equal(next.signal.aborted, false);
  next.finish();
  await next.cancel();
  assert.deepEqual(ids, ['old'], 'a terminal successful session must not be cancelled');
});

test('CloudSync filter parsing helpers', () => {
  assert.deepEqual(
    parseCloudSyncRuleList('*.tmp\n.DS_Store, @eaDir/**，*.tmp\n  '),
    ['*.tmp', '.DS_Store', '@eaDir/**'],
  );
  assert.deepEqual(
    normalizeCloudSyncExtensions('tmp, .LOG, *.part, .tmp'),
    ['.tmp', '.log', '.part'],
  );
});

test('CloudSync cross-layer history contract: real Python get_task_history() 21 entries -> frontend parser & timestamp formatter', async () => {
  const { execFileSync } = await import('node:child_process');
  const { formatCloudSyncHistoryTimestamp, normalizeCloudSyncTaskHistoryPayload } = await import('../workbenches/cloudsync/presentationModel');
  const pyScript = `
import json, tempfile
from pathlib import Path
from hub.services.cloudsync_service import CloudSyncBackend, CloudProviderGateway

class _StubGw(CloudProviderGateway):
    def verify_and_start_device_auth(self, provider_id, app_id):
        return {"qrCodeToken": "q1", "qrUrl": "https://example.invalid/q1", "expiresInSec": 300}
    def poll_device_auth(self, provider_id, app_id, qr_code_token):
        return {"status": "authorized", "accountId": "acct-21", "accountName": "U21", "accessToken": "t", "refreshToken": "r"}
    def probe_account_health(self, provider_id, app_id, access_token):
        return {"ok": True}
    def execute_resumable_sync(self, **kw):
        return {"completed": True, "transferredBytes": 0}

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    pool = root / "nas" / "pool0"
    (pool / "u10001" / "data" / "Sync21").mkdir(parents=True)
    ts = [1775989000]
    b = CloudSyncBackend(
        provider_id="115sync",
        state_dir=root / "state",
        pool_mount=pool,
        owner_id="u10001",
        gateway=_StubGw(),
        wall_clock=lambda: ts[0],
        start_workers=False,
        require_pool_ready=False,
        require_pool_mount=False,
    )
    try:
        b.verify_and_save_app_id("app-21")
        b.poll_qr_session()
        t = b.create_task(
            name="CrossLayer21",
            direction="bidirectional",
            nas_path="/nas/pool0/u10001/data/Sync21",
            cloud_path="/Sync21",
            schedule="manual",
        )
        for i in range(21):
            ts[0] = 1775989000 + i * 60
            b._append_task_history(
                "acct-21",
                t["id"],
                path=f"dir/item-{i:02d}.bin",
                direction="bidirectional",
                status="transferred" if i % 2 == 0 else "skipped",
                bytes_count=1024 * (i + 1),
                reason="" if i % 2 == 0 else "命中排除规则",
            )
        p1 = b.get_task_history(task_id=t["id"], page=1, page_size=20)
        p2 = b.get_task_history(task_id=t["id"], page=2, page_size=20)
        print(json.dumps({"p1": p1, "p2": p2}, ensure_ascii=False))
    finally:
        b.close()
`;
  const rawJson = execFileSync('python3', ['-X', 'utf8', '-c', pyScript], {
    cwd: process.cwd(),
    encoding: 'utf-8',
  });
  const { p1: rawP1, p2: rawP2 } = JSON.parse(rawJson) as { p1: unknown; p2: unknown };

  const page1 = normalizeCloudSyncTaskHistoryPayload(rawP1, 1);
  assert.ok(page1);
  assert.equal(page1.entries.length, 20);
  assert.equal(page1.total, 21);
  assert.equal(page1.page, 1);
  assert.equal(page1.totalPages, 2);
  assert.equal(page1.hasMore, true);
  assert.equal(page1.page < page1.totalPages, true);
  assert.equal(page1.entries[0].path, 'dir/item-20.bin');
  const formatted1 = formatCloudSyncHistoryTimestamp(page1.entries[0].timestamp);
  assert.match(formatted1, /^2026\//);

  const page2 = normalizeCloudSyncTaskHistoryPayload(rawP2, 2);
  assert.ok(page2);
  assert.equal(page2.entries.length, 1);
  assert.equal(page2.total, 21);
  assert.equal(page2.page, 2);
  assert.equal(page2.totalPages, 2);
  assert.equal(page2.hasMore, false);
  assert.equal(page2.page >= page2.totalPages, true);
  assert.equal(page2.entries[0].path, 'dir/item-00.bin');
  const formatted2 = formatCloudSyncHistoryTimestamp(page2.entries[0].timestamp);
  assert.match(formatted2, /^2026\//);
});
