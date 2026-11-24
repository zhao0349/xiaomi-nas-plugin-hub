import {
  buildEndpointUrl,
  resolveWorkbenchRuntimeContext,
  setInlineWorkbenchRuntimeContext,
} from './workbenchClient';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { ThemeProvider } from '../components/ThemeProvider.tsx';
import { CloudSyncWorkbench } from '../workbenches/CloudSyncWorkbench.tsx';
import { DockerWorkbench } from '../workbenches/DockerWorkbench.tsx';
import { DownloadWorkbench } from '../workbenches/DownloadWorkbench.tsx';
import { M5C_PLUGIN_METADATA, M5cWorkbenchHost } from '../workbenches/M5cWorkbenchHost.tsx';
import { WebdavWorkbench } from '../workbenches/WebdavWorkbench.tsx';
import { FolderBrowserModal } from '../components/FolderBrowserModal.tsx';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

import {
  cancelMobilePickerDraft,
  canSaveWebdavTask,
  computeWebdavRouteSummary,
  computeWheelViewport,
  confirmMobilePickerDraft,
  connectCloudSyncAccount,
  createInitialCloudSyncState,
  createInitialWebdavTaskForm,
  DOCKER_RESTART_POLICY_OPTIONS,
  executeCloudLogoutRecoveryAction,
  executeCloudLogoutSuccess,
  filterDownloadTasks,
  formatWorkbenchMutationFeedback,
  mergeDirectoryOptions,
  getActiveAccountTasks,
  getCloudExceptionPresentation,
  getCloudLogoutModalPresentation,
  inferDownloadTaskName,
  isProtectedDockerContainer,
  isTopTransientModalLayer,
  normalizeDockerComposeEnginePayload,
  normalizeDockerOverviewPayload,
  resolveDockerContainersEmptyState,
  openChangeAppIdFlow,
  openCloudLogoutModal,
  openMobilePickerDraft,
  PC_BACKUP_MOBILE_GUIDANCE_TEXT,
  PC_BACKUP_STEP_1_TITLE,
  pushTransientModalLayer,
  removeTransientModalLayer,
  isExplicitDemoSearch,
  resolveCreateSubfolderAttempt,
  resolveDockerctlOverviewRequestTarget,
  resolveInitialWorkbenchExecutionMode,
  resolvePluginOpenRoute,
  buildPcBackupCompanionRequestHeaders,
  buildPcBackupDraftJob,
  PC_BACKUP_COMPANION_SELECT_FOLDER_URL,
  PC_BACKUP_COMPANION_TOKEN_HEADER,
  resolvePcBackupCompanionToken,
  resolvePcBackupFolderBridgeOutcome,
  resolvePcBackupFolderBridgeTarget,
  resolvePcBackupSourceStepMode,
  resolveTaskProgressPresentation,
  resolveVerifyAppIdFailure,
  resolveVerifyAppIdSuccess,
  safeDecodeUriComponent,
  SEED_WEBDAV_CONNECTIONS,
  setCloudLogoutWipeOption,
  setWebdavConnection,
  setWebdavDirection,
  setWebdavDirectoryPath,
  sortDockerImages,
  startVerifyAppId,
  stepWheelIndex,
  updateMobilePickerDraft,
  WEBDAV_SCHEDULE_OPTIONS,
} from './m5cWorkbenches.ts';

test('AdaptivePicker Category II wheel viewport computes 3 visible items at edges and 5 in center', () => {
  const firstSlots = computeWheelViewport(WEBDAV_SCHEDULE_OPTIONS, 0);
  assert.equal(firstSlots.length, 5);
  assert.equal(firstSlots[0].option, null);
  assert.equal(firstSlots[1].option, null);
  assert.equal(firstSlots[2].option?.value, 'manual');
  assert.equal(firstSlots[3].option?.value, '15m');
  assert.equal(firstSlots[4].option?.value, '1h');
  assert.equal(firstSlots.filter((s) => s.option !== null).length, 3);

  const middleSlots = computeWheelViewport(WEBDAV_SCHEDULE_OPTIONS, 2);
  assert.equal(middleSlots.filter((s) => s.option !== null).length, 5);
  assert.equal(middleSlots[2].option?.value, '1h');

  const lastSlots = computeWheelViewport(WEBDAV_SCHEDULE_OPTIONS, 4);
  assert.equal(lastSlots.filter((s) => s.option !== null).length, 3);
  assert.equal(lastSlots[2].option?.value, '24h');
  assert.equal(lastSlots[3].option, null);
  assert.equal(lastSlots[4].option, null);

  assert.equal(stepWheelIndex(5, 0, -1), 0);
  assert.equal(stepWheelIndex(5, 2, 1), 3);
  assert.equal(stepWheelIndex(5, 4, 2), 4);
});

test('AdaptivePicker mobile draft state discards on cancel and commits on confirm', () => {
  let draft = openMobilePickerDraft<string>('1h');
  draft = updateMobilePickerDraft(draft, '24h');
  assert.equal(draft.committedValue, '1h');
  assert.equal(draft.draftValue, '24h');

  const cancelled = cancelMobilePickerDraft(draft);
  assert.equal(cancelled.isOpen, false);
  assert.equal(cancelled.committedValue, '1h');
  assert.equal(cancelled.draftValue, '1h');

  const confirmed = confirmMobilePickerDraft(draft);
  assert.equal(confirmed.isOpen, false);
  assert.equal(confirmed.committedValue, '24h');
});

test('Type B Task Completion ProgressBar stays blue at 95% and 100% confirming, turns green only when serverConfirmedCompleted is true', () => {
  const p95 = resolveTaskProgressPresentation(95, false, 'transferring');
  assert.equal(p95.tone, 'primary');
  assert.equal(p95.statusText, '95%');

  const p100Unconfirmed = resolveTaskProgressPresentation(100, false, 'confirming');
  assert.equal(p100Unconfirmed.tone, 'primary');
  assert.equal(p100Unconfirmed.statusText, '已传输 100% · 正在确认');
  assert.equal(p100Unconfirmed.isIndeterminateConfirm, true);

  // Conflict guard (PR #29 Review Item 4): status='completed' with serverConfirmedCompleted=false MUST NOT turn green
  const pConflictUnconfirmed = resolveTaskProgressPresentation(100, false, 'completed');
  assert.equal(pConflictUnconfirmed.tone, 'primary');
  assert.equal(pConflictUnconfirmed.statusText, '已传输 100% · 正在确认');
  assert.equal(pConflictUnconfirmed.isIndeterminateConfirm, true);

  const pCompleted = resolveTaskProgressPresentation(100, true, 'completed');
  assert.equal(pCompleted.tone, 'success');
  assert.equal(pCompleted.statusText, '已完成');
  assert.equal(pCompleted.isIndeterminateConfirm, false);
});

test('WebDAV task form direction toggle swaps route summary endpoints while connection change resets remote path', () => {
  let form = createInitialWebdavTaskForm(SEED_WEBDAV_CONNECTIONS);
  form = setWebdavDirectoryPath(form, 'nas', '/nas/pool0/u10001/data/Photos');
  form = setWebdavDirectoryPath(form, 'remote', '/Backup/Photos');

  const uploadRoute = computeWebdavRouteSummary(form, SEED_WEBDAV_CONNECTIONS);
  assert.equal(uploadRoute.source, 'NAS (/nas/pool0/u10001/data/Photos)');
  assert.equal(uploadRoute.destination, '家庭备份盘 (/Backup/Photos)');
  assert.equal(canSaveWebdavTask(form), true);

  // Direction toggle only swaps source/destination, preserving both paths
  const downloadForm = setWebdavDirection(form, 'download');
  assert.equal(downloadForm.nasPath, '/nas/pool0/u10001/data/Photos');
  assert.equal(downloadForm.remotePath, '/Backup/Photos');
  const downloadRoute = computeWebdavRouteSummary(downloadForm, SEED_WEBDAV_CONNECTIONS);
  assert.equal(downloadRoute.source, '家庭备份盘 (/Backup/Photos)');
  assert.equal(downloadRoute.destination, 'NAS (/nas/pool0/u10001/data/Photos)');

  // Connection switch preserves task name, direction, NAS path, and schedule, but resets remotePath
  const switchedForm = setWebdavConnection(form, 'conn-work', SEED_WEBDAV_CONNECTIONS);
  assert.equal(switchedForm.name, form.name);
  assert.equal(switchedForm.direction, 'upload');
  assert.equal(switchedForm.nasPath, '/nas/pool0/u10001/data/Photos');
  assert.equal(switchedForm.schedule, '6h');
  assert.equal(switchedForm.remotePath, '');
  assert.equal(switchedForm.remotePlaceholder, '请选择工作盘中的目录');
  assert.equal(canSaveWebdavTask(switchedForm), false);

  const switchedRoute = computeWebdavRouteSummary(switchedForm, SEED_WEBDAV_CONNECTIONS);
  assert.equal(switchedRoute.source, 'NAS (/nas/pool0/u10001/data/Photos)');
  assert.equal(switchedRoute.destination, '待选择');

  const reselectedForm = setWebdavDirectoryPath(switchedForm, 'remote', '/Projects/2026');
  assert.equal(canSaveWebdavTask(reselectedForm), true);
  assert.equal(
    computeWebdavRouteSummary(reselectedForm, SEED_WEBDAV_CONNECTIONS).destination,
    '工作盘 (/Projects/2026)',
  );

  // Leading/trailing spaces in remote folder names MUST be preserved verbatim across selection & summary
  const spacePathForm = setWebdavDirectoryPath(switchedForm, 'remote', '/Archive ');
  assert.equal(spacePathForm.remotePath, '/Archive ');
  assert.equal(canSaveWebdavTask(spacePathForm), true);
  assert.equal(
    computeWebdavRouteSummary(spacePathForm, SEED_WEBDAV_CONNECTIONS).destination,
    '工作盘 (/Archive )',
  );
  const leadingSpaceForm = setWebdavDirectoryPath(switchedForm, 'remote', '/ Photos');
  assert.equal(leadingSpaceForm.remotePath, '/ Photos');
  assert.equal(
    computeWebdavRouteSummary(leadingSpaceForm, SEED_WEBDAV_CONNECTIONS).destination,
    '工作盘 (/ Photos)',
  );
});

test('Docker workbench image sorting, restart policy dual-line options, and miot_central protection', () => {
  assert.equal(isProtectedDockerContainer('miot_central'), true);
  assert.equal(isProtectedDockerContainer('/miot_central'), true);
  assert.equal(isProtectedDockerContainer('jellyfin'), false);
  assert.equal(DOCKER_RESTART_POLICY_OPTIONS.length, 4);
  assert.ok(DOCKER_RESTART_POLICY_OPTIONS.every((opt) => Boolean(opt.description)));

  const images = [
    {
      id: '1',
      repository: 'jellyfin/jellyfin',
      tag: 'latest',
      sizeText: '1.1 GB',
      pulledAtMs: 200,
      createdAtMs: 150,
      pulledAtLabel: '',
      createdAtLabel: '',
      inUse: true,
    },
    {
      id: '2',
      repository: 'linuxserver/qbittorrent',
      tag: 'latest',
      sizeText: '420 MB',
      pulledAtMs: 500,
      createdAtMs: 100,
      pulledAtLabel: '',
      createdAtLabel: '',
      inUse: true,
    },
  ];
  assert.equal(sortDockerImages(images, 'pulled_desc')[0].id, '2');
  assert.equal(sortDockerImages(images, 'pulled_asc')[0].id, '1');
  assert.equal(sortDockerImages(images, 'created_desc')[0].id, '1');
});

test('PCBackup Step 1 title, cross-device mobile guidance, and folder bridge failure guard', () => {
  assert.equal(PC_BACKUP_STEP_1_TITLE, '1 · 选择这台电脑上的源目录');
  assert.equal(
    PC_BACKUP_MOBILE_GUIDANCE_TEXT,
    '请在要备份的电脑上打开桌面客户端，选择源目录',
  );
  assert.equal(resolvePcBackupSourceStepMode(false), 'desktop_local_picker');
  assert.equal(resolvePcBackupSourceStepMode(true), 'mobile_cross_device_notice');

  // PR #29 Review Item 3: Bridge failure must never fabricate a selected folder path
  const failedBridge = resolvePcBackupFolderBridgeOutcome({ ok: false, path: null });
  assert.equal(failedBridge.ok, false);
  assert.equal(failedBridge.selectedPath, '');
  assert.ok(failedBridge.error && failedBridge.error.includes('未能连接这台电脑上的 PC 备份桌面伴侣桥接'));
  assert.equal(failedBridge.notice, null);

  const emptyPathBridge = resolvePcBackupFolderBridgeOutcome({ ok: true, path: '   ' });
  assert.equal(emptyPathBridge.ok, false);
  assert.equal(emptyPathBridge.selectedPath, '');

  // Missing deviceScope must fail-closed even when ok=true and path is non-empty
  const missingScopeBridge = resolvePcBackupFolderBridgeOutcome({
    ok: true,
    path: 'E:\\WorkProjects\\2026_RAW',
    bridgeSource: 'native_host',
  });
  assert.equal(missingScopeBridge.ok, false);
  assert.equal(missingScopeBridge.selectedPath, '');
  assert.ok(missingScopeBridge.error?.includes('deviceScope="local_pc"'));

  const validBridge = resolvePcBackupFolderBridgeOutcome({
    ok: true,
    path: 'E:\\WorkProjects\\2026_RAW',
    deviceScope: 'local_pc',
    bridgeSource: 'local_companion',
    companionToken: 'pair-token-2026',
  });
  assert.equal(validBridge.ok, true);
  assert.equal(validBridge.selectedPath, 'E:\\WorkProjects\\2026_RAW');
  assert.equal(validBridge.error, null);
});

test('qBittorrent task status filter and fault-tolerant download task name parser (malformed percent & invalid UTF-8)', () => {
  const tasks = [
    {
      id: 't1',
      name: 'Ubuntu ISO',
      sizeText: '4.7 GB',
      downloadSpeedText: '24.5 MiB/s',
      uploadSpeedText: '1.2 MiB/s',
      etaText: '2m',
      percent: 65,
      serverConfirmedCompleted: false,
      status: 'transferring' as const,
      category: 'downloading' as const,
      savePath: '/nas/pool0/u10001/data',
      peersText: '28/45',
    },
    {
      id: 't2',
      name: 'Debian ISO',
      sizeText: '3.9 GB',
      downloadSpeedText: '0 B/s',
      uploadSpeedText: '512 KiB/s',
      etaText: '已完成',
      percent: 100,
      serverConfirmedCompleted: true,
      status: 'completed' as const,
      category: 'completed' as const,
      savePath: '/nas/pool0/u10001/data',
      peersText: '0/12',
    },
  ];
  assert.equal(filterDownloadTasks(tasks, 'all').length, 2);
  assert.equal(filterDownloadTasks(tasks, 'downloading').length, 1);
  assert.equal(filterDownloadTasks(tasks, 'completed').length, 1);
  assert.equal(filterDownloadTasks(tasks, 'stopped').length, 0);

  // PR #29 Review Item 5: Malformed percent and invalid UTF-8 escape sequences never throw URIError
  assert.equal(
    inferDownloadTaskName('https://example.org/100%-complete.zip', 3),
    '100%-complete.zip',
  );
  assert.equal(
    inferDownloadTaskName('https://example.org/releases/Ubuntu%2024.04%20100%-ready%ZZ.iso?mirror=cn', 4),
    'Ubuntu 24.04 100%-ready%ZZ.iso',
  );
  assert.equal(
    inferDownloadTaskName(
      'magnet:?xt=urn:btih:0123456789abcdef&dn=Arch%E0%A4%ALinux+2026%20100%.iso&tr=udp%3A%2F%2Ftracker',
      5,
    ),
    'Arch%E0%A4%ALinux 2026 100%.iso',
  );
  assert.equal(safeDecodeUriComponent('100%-complete%20build%E0%A4%A.tar.gz'), '100%-complete build%E0%A4%A.tar.gz');
});

test('Cloud Sync App ID verify-before-save preserves saved config on failure and requires QR after success', () => {
  let state = createInitialCloudSyncState('115sync');
  const originalSavedAppId = state.savedAppId;

  state = openChangeAppIdFlow(state);
  state = startVerifyAppId(state, 'bad-app-id');
  state = resolveVerifyAppIdFailure(state, 'invalid_app_id');
  assert.equal(state.savedAppId, originalSavedAppId);
  assert.equal(state.appIdInput, 'bad-app-id');
  assert.equal(state.appIdVerifyError, '此 App ID 不可用，请核对后重新输入');

  state = startVerifyAppId(state, '115-open-999999');
  state = resolveVerifyAppIdFailure(state, 'network_error');
  assert.equal(state.savedAppId, originalSavedAppId);
  assert.equal(state.appIdVerifyError, '暂时无法验证，请重试');

  state = resolveVerifyAppIdSuccess(state, '115-open-999999');
  assert.equal(state.savedAppId, '115-open-999999');
  assert.equal(state.phase, 'qr_connecting');
  assert.equal(state.activeAccount, null);
});

test('Cloud Sync dual-level logout modal switches copy and button in-place and isolates multi-account tasks', () => {
  let state = createInitialCloudSyncState('115sync');
  assert.equal(getActiveAccountTasks(state).length, 2);

  state = openCloudLogoutModal(state);
  const level1 = getCloudLogoutModalPresentation(state);
  assert.equal(level1.bodyCopy, '任务将暂停并保存进度。重新登录此账号后可继续。');
  assert.equal(level1.primaryButtonLabel, '退出账号');
  assert.equal(level1.primaryButtonTone, 'default');
  assert.equal(level1.showCompletedPaths, false);

  state = setCloudLogoutWipeOption(state, true);
  const level2 = getCloudLogoutModalPresentation(state);
  assert.equal(
    level2.bodyCopy,
    '此账号的任务、断点、缓存和未完成文件将被删除，无法续传。已完成文件保留。',
  );
  assert.equal(level2.primaryButtonLabel, '清理并退出');
  assert.equal(level2.primaryButtonTone, 'danger');
  assert.equal(level2.showCompletedPaths, true);
  assert.ok(level2.formattedCompletedPaths.includes('NAS · /nas/pool0/u10001/data/Photos'));
  assert.ok(level2.formattedCompletedPaths.includes('115 网盘 · /Backup/MiNAS_Photos'));

  // Test Level 1 logout preserves App ID and pauses unfinished tasks
  state = setCloudLogoutWipeOption(state, false);
  state = executeCloudLogoutSuccess(state);
  assert.equal(state.phase, 'qr_connecting');
  assert.equal(state.savedAppId, '115-open-884210');

  // Connect secondary account -> sees its own isolated empty task list
  state = connectCloudSyncAccount(state, '115-acct-studio');
  assert.equal(getActiveAccountTasks(state).length, 0);

  // Reconnect main account -> sees paused task preserved
  state = connectCloudSyncAccount(state, '115-acct-main');
  assert.equal(getActiveAccountTasks(state).length, 2);
  assert.equal(getActiveAccountTasks(state)[1].status, 'paused');
});

test('Cloud Sync logout recovery actions: refresh_status never logs out or wipes tasks on timeout_unknown', () => {
  let state = createInitialCloudSyncState('115sync');
  state = openCloudLogoutModal(state);
  state = setCloudLogoutWipeOption(state, true);
  state = { ...state, logoutFailure: 'timeout_unknown' };

  // 1. timeout_unknown -> refresh_status with wipe checked MUST keep account connected and preserve tasks
  const refreshed = executeCloudLogoutRecoveryAction(state, 'refresh_status', {
    executionMode: 'demo',
    serverConfirmedLoggedOut: false,
  });
  assert.equal(refreshed.outcome, 'reconciled_still_connected');
  assert.equal(refreshed.state.phase, 'connected');
  assert.equal(refreshed.state.activeAccount?.accountId, '115-acct-main');
  assert.equal(getActiveAccountTasks(refreshed.state).length, 2);
  assert.equal(refreshed.state.logoutFailure, null);

  // 2. cleanup_incomplete -> continue_cleanup in live mode blocks fake completion when backend unconfirmed
  const incompleteState = { ...state, logoutFailure: 'cleanup_incomplete' as const };
  const liveCleanup = executeCloudLogoutRecoveryAction(incompleteState, 'continue_cleanup', {
    executionMode: 'live',
  });
  assert.equal(liveCleanup.outcome, 'blocked_backend_unconfirmed');
  assert.equal(liveCleanup.state.phase, 'connected');
  assert.equal(getActiveAccountTasks(liveCleanup.state).length, 2);

  // In demo mode, continue_cleanup completes Level 2 cleanup logout with explicit [演示模拟] notice
  const demoCleanup = executeCloudLogoutRecoveryAction(incompleteState, 'continue_cleanup', {
    executionMode: 'demo',
  });
  assert.equal(demoCleanup.outcome, 'cleanup_completed_demo');
  assert.equal(demoCleanup.state.phase, 'qr_connecting');
  assert.equal(demoCleanup.state.tasksByAccountId['115-acct-main'].length, 0);
  assert.ok(demoCleanup.notice.startsWith('[演示模拟]'));

  // 3. pause_failed -> retry_logout in live mode blocks fake logout; in demo mode pauses tasks and logs out
  let pauseFailState = createInitialCloudSyncState('115sync');
  pauseFailState = {
    ...openCloudLogoutModal(pauseFailState),
    logoutWipeLocalData: false,
    logoutFailure: 'pause_failed',
  };
  const liveRetry = executeCloudLogoutRecoveryAction(pauseFailState, 'retry_logout', {
    executionMode: 'live',
  });
  assert.equal(liveRetry.outcome, 'blocked_backend_unconfirmed');
  assert.equal(liveRetry.state.phase, 'connected');

  const demoRetry = executeCloudLogoutRecoveryAction(pauseFailState, 'retry_logout', {
    executionMode: 'demo',
  });
  assert.equal(demoRetry.outcome, 'logout_completed_demo');
  assert.equal(demoRetry.state.phase, 'qr_connecting');
  assert.equal(demoRetry.state.tasksByAccountId['115-acct-main'].length, 2);
  assert.equal(demoRetry.state.tasksByAccountId['115-acct-main'][1].status, 'paused');
});

test('Workbench execution mode boundary and transient modal stack Escape order', () => {
  assert.equal(resolveInitialWorkbenchExecutionMode({ isHubPreview: false, search: '?workbench=dockerctl' }), 'live');
  assert.equal(resolveInitialWorkbenchExecutionMode({ isHubPreview: true, search: '' }), 'demo');
  assert.equal(resolveInitialWorkbenchExecutionMode({ isHubPreview: false, search: '?workbench=115sync&demo=1' }), 'demo');
  assert.equal(resolveInitialWorkbenchExecutionMode({ isHubPreview: false, search: '?mode=demo' }), 'demo');

  const liveMutation = formatWorkbenchMutationFeedback('live', '容器重启', '已重启容器');
  assert.equal(liveMutation.allowedInFrontend, false);
  assert.ok(liveMutation.message.includes('真实设备模式'));

  const demoMutation = formatWorkbenchMutationFeedback('demo', '容器重启', '已重启容器');
  assert.equal(demoMutation.allowedInFrontend, true);
  assert.ok(demoMutation.message.startsWith('[演示模拟]'));

  let stack: string[] = [];
  stack = pushTransientModalLayer(stack, 'webdav-task-modal');
  stack = pushTransientModalLayer(stack, 'webdav-nested-folder-browser');
  assert.equal(isTopTransientModalLayer(stack, 'webdav-task-modal'), false);
  assert.equal(isTopTransientModalLayer(stack, 'webdav-nested-folder-browser'), true);

  stack = removeTransientModalLayer(stack, 'webdav-nested-folder-browser');
  assert.equal(isTopTransientModalLayer(stack, 'webdav-task-modal'), true);
});

test('Cloud Sync exception routing maps 3 failure modes to exact single primary actions', () => {
  const e1 = getCloudExceptionPresentation('aliyundrivesync', 'app_id_invalid', '小米家庭云盘');
  assert.equal(e1.badgeText, 'App ID 已失效');
  assert.equal(e1.primaryButtonLabel, '更换 App ID');

  const e2 = getCloudExceptionPresentation('aliyundrivesync', 'auth_expired', '小米家庭云盘');
  assert.equal(e2.badgeText, '授权已失效');
  assert.equal(e2.primaryButtonLabel, '重新扫码');

  const e3 = getCloudExceptionPresentation('aliyundrivesync', 'network_unreachable', '小米家庭云盘');
  assert.equal(e3.badgeText, '暂时无法连接');
  assert.equal(e3.primaryButtonLabel, '↻ 重试');
});

test('Plugin open routing matrix: host bridge x preview/demo/live priority', () => {
  assert.equal(isExplicitDemoSearch('?demo=1'), true);
  assert.equal(isExplicitDemoSearch('?mode=demo'), true);
  assert.equal(isExplicitDemoSearch('?workbench=115sync&demo=true'), true);
  assert.equal(isExplicitDemoSearch('?mode=live'), false);
  assert.equal(isExplicitDemoSearch(''), false);

  // 1. Non-preview + host bridge present + no demo query -> opens real managed plugin via host_bridge
  assert.deepEqual(
    resolvePluginOpenRoute({
      pluginId: '115sync',
      entryUrl: '/plugin/u10001/115sync/',
      isPreview: false,
      hasHostBridge: true,
      search: '',
    }),
    { target: 'host_bridge' },
  );

  // 2. Non-preview + host bridge present + explicit ?demo=1 or ?mode=demo -> opens M5c workbench in demo mode
  assert.deepEqual(
    resolvePluginOpenRoute({
      pluginId: '115sync',
      entryUrl: '/plugin/u10001/115sync/',
      isPreview: false,
      hasHostBridge: true,
      search: '?demo=1',
    }),
    { target: 'm5c_workbench', pluginId: '115sync', executionMode: 'demo' },
  );
  assert.deepEqual(
    resolvePluginOpenRoute({
      pluginId: 'dockerctl',
      entryUrl: '/plugin/u10001/dockerctl/',
      isPreview: false,
      hasHostBridge: true,
      search: '?mode=demo',
    }),
    { target: 'm5c_workbench', pluginId: 'dockerctl', executionMode: 'demo' },
  );

  // 3. Preview mode + host bridge present -> opens M5c workbench in demo mode
  assert.deepEqual(
    resolvePluginOpenRoute({
      pluginId: 'webdav',
      entryUrl: '/plugin/u10001/webdav/',
      isPreview: true,
      hasHostBridge: true,
      search: '',
    }),
    { target: 'm5c_workbench', pluginId: 'webdav', executionMode: 'demo' },
  );

  // 4. Non-preview + no host bridge -> opens M5c workbench in live mode (or demo if ?demo=1)
  assert.deepEqual(
    resolvePluginOpenRoute({
      pluginId: 'qbittorrent',
      entryUrl: '/plugin/u10001/qbittorrent/',
      isPreview: false,
      hasHostBridge: false,
      search: '',
    }),
    { target: 'm5c_workbench', pluginId: 'qbittorrent', executionMode: 'live' },
  );

  // 5. Non-M5c plugin (e.g. devicemanager) routes to host_bridge or toast_fallback
  assert.deepEqual(
    resolvePluginOpenRoute({
      pluginId: 'devicemanager',
      entryUrl: '/plugin/u10001/devicemanager/',
      isPreview: false,
      hasHostBridge: true,
      search: '?demo=1',
    }),
    { target: 'host_bridge' },
  );
  assert.deepEqual(
    resolvePluginOpenRoute({
      pluginId: 'devicemanager',
      entryUrl: '/plugin/u10001/devicemanager/',
      isPreview: false,
      hasHostBridge: false,
      search: '',
    }),
    { target: 'toast_fallback' },
  );
});

test('Live mode initial CloudSync state is strictly unconfigured with zero fake accounts or completed tasks', () => {
  const live115 = createInitialCloudSyncState('115sync', 'live');
  assert.equal(live115.phase, 'unconfigured');
  assert.equal(live115.savedAppId, '');
  assert.equal(live115.activeAccount, null);
  assert.deepEqual(live115.knownAccounts, {});
  assert.deepEqual(getActiveAccountTasks(live115), []);

  const demo115 = createInitialCloudSyncState('115sync', 'demo');
  assert.equal(demo115.phase, 'connected');
  assert.ok(demo115.activeAccount !== null);
  assert.equal(getActiveAccountTasks(demo115).length, 2);
});

test('FolderBrowserModal subfolder creation guard rejects fake directory creation in live mode and allows sandbox creation in demo mode', () => {
  const dirs = ['/nas/pool0/u10001/data', '/nas/pool0/u10001/data/Photos'];

  const liveAttempt = resolveCreateSubfolderAttempt({
    executionMode: 'live',
    currentPath: '/nas/pool0/u10001/data/Photos',
    customSubfolder: '2026_RAW',
    availableDirs: dirs,
  });
  assert.equal(liveAttempt.allowed, false);
  assert.deepEqual(liveAttempt.nextDirectories, dirs);
  assert.equal(liveAttempt.selectedPath, '/nas/pool0/u10001/data/Photos');
  assert.ok(liveAttempt.message?.includes('真实设备模式'));

  const demoAttempt = resolveCreateSubfolderAttempt({
    executionMode: 'demo',
    currentPath: '/nas/pool0/u10001/data/Photos',
    customSubfolder: '2026_RAW',
    availableDirs: dirs,
  });
  assert.equal(demoAttempt.allowed, true);
  assert.deepEqual(demoAttempt.nextDirectories, ['/nas/pool0/u10001/data', '/nas/pool0/u10001/data/Photos', '/nas/pool0/u10001/data/Photos/2026_RAW']);
  assert.equal(demoAttempt.selectedPath, '/nas/pool0/u10001/data/Photos/2026_RAW');
  assert.ok(demoAttempt.message?.startsWith('[演示模拟]'));
});

test('Cloud Sync timeout_unknown refresh_status distinguishes confirmed_connected, confirmed_logged_out, and unavailable in live mode', () => {
  let state = createInitialCloudSyncState('115sync', 'demo');
  state = openCloudLogoutModal(state);
  state = setCloudLogoutWipeOption(state, true);
  state = { ...state, logoutFailure: 'timeout_unknown' };

  // 1. Live mode without authoritative backend response -> reconciliation_unavailable, keeps timeout_unknown and tasks intact
  const liveUnavail = executeCloudLogoutRecoveryAction(state, 'refresh_status', {
    executionMode: 'live',
  });
  assert.equal(liveUnavail.outcome, 'reconciliation_unavailable');
  assert.equal(liveUnavail.state.logoutFailure, 'timeout_unknown');
  assert.equal(liveUnavail.state.phase, 'connected');
  assert.equal(getActiveAccountTasks(liveUnavail.state).length, 2);
  assert.ok(liveUnavail.notice.includes('尚未核实'));

  // 2. Explicit confirmed_connected receipt in live mode -> clears timeout_unknown and keeps tasks
  const liveConnected = executeCloudLogoutRecoveryAction(state, 'refresh_status', {
    executionMode: 'live',
    reconciliationStatus: 'confirmed_connected',
  });
  assert.equal(liveConnected.outcome, 'reconciled_still_connected');
  assert.equal(liveConnected.state.logoutFailure, null);
  assert.equal(liveConnected.state.phase, 'connected');
  assert.equal(getActiveAccountTasks(liveConnected.state).length, 2);

  // 3. Explicit confirmed_logged_out receipt -> transitions to qr_connecting
  const liveLoggedOut = executeCloudLogoutRecoveryAction(state, 'refresh_status', {
    executionMode: 'live',
    reconciliationStatus: 'confirmed_logged_out',
  });
  assert.equal(liveLoggedOut.outcome, 'reconciled_logged_out');
  assert.equal(liveLoggedOut.state.phase, 'qr_connecting');
});

test('PCBackup bridge target enforces fail-closed deviceScope==="local_pc" and companion token headers', () => {
  const ipcTarget = resolvePcBackupFolderBridgeTarget({ hasDesktopIpcBridge: true });
  assert.deepEqual(ipcTarget, { mode: 'desktop_ipc', endpointUrl: null });

  const loopbackTarget = resolvePcBackupFolderBridgeTarget({ hasDesktopIpcBridge: false });
  assert.deepEqual(loopbackTarget, {
    mode: 'loopback_http',
    endpointUrl: PC_BACKUP_COMPANION_SELECT_FOLDER_URL,
  });
  assert.ok(loopbackTarget.endpointUrl?.startsWith('http://127.0.0.1:19303/'));

  // Companion token resolution & header builder
  assert.equal(
    resolvePcBackupCompanionToken({ inputToken: '  ', windowToken: 'win-tok-1', metaToken: 'meta-tok' }),
    'win-tok-1',
  );
  const headersWithToken = buildPcBackupCompanionRequestHeaders('pair-abc-123');
  assert.equal(headersWithToken[PC_BACKUP_COMPANION_TOKEN_HEADER], 'pair-abc-123');
  assert.equal(headersWithToken.Accept, 'application/json');

  // Missing companion token on local_companion loopback must fail-closed
  const missingTokenRejected = resolvePcBackupFolderBridgeOutcome({
    ok: true,
    path: 'D:\\Photos',
    deviceScope: 'local_pc',
    bridgeSource: 'local_companion',
    companionToken: '',
  });
  assert.equal(missingTokenRejected.ok, false);
  assert.ok(missingTokenRejected.error?.includes('X-PCBackup-Companion-Token'));

  // HTTP 401/403 from companion must fail-closed with auth rejection message
  const unauthorizedRejected = resolvePcBackupFolderBridgeOutcome({
    ok: false,
    status: 401,
    path: 'D:\\Photos',
    deviceScope: 'local_pc',
    bridgeSource: 'local_companion',
    companionToken: 'bad-token',
  });
  assert.equal(unauthorizedRejected.ok, false);
  assert.ok(unauthorizedRejected.error?.includes('401/403'));

  // NAS deviceScope rejected
  const nasScopeRejected = resolvePcBackupFolderBridgeOutcome({
    ok: true,
    path: '/nas/pool0/u10001/data/Photos',
    deviceScope: 'nas',
    bridgeSource: 'native_host',
  });
  assert.equal(nasScopeRejected.ok, false);
  assert.equal(nasScopeRejected.selectedPath, '');
  assert.ok(nasScopeRejected.error?.includes('deviceScope="nas"'));

  // Unknown or null deviceScope rejected (fail-closed)
  for (const invalidScope of [null, undefined, '', 'unknown_host']) {
    const res = resolvePcBackupFolderBridgeOutcome({
      ok: true,
      path: 'C:\\Users\\Xiaomi\\Desktop',
      deviceScope: invalidScope,
      bridgeSource: 'native_host',
    });
    assert.equal(res.ok, false);
    assert.equal(res.selectedPath, '');
    assert.ok(res.error?.includes('deviceScope="local_pc"'));
  }
});

test('DockerWorkbench SSR component render: live mode renders empty state and unverified Bento summary without seed containers', () => {
  const liveHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, { executionMode: 'live' }),
  );
  assert.ok(liveHtml.includes('data-testid="docker-live-empty-state"'));
  assert.ok(liveHtml.includes('尚未连接 Docker 守护进程接口'));
  assert.ok(!liveHtml.includes('jellyfin-hw'));
  assert.ok(!liveHtml.includes('immich-server'));
  assert.ok(!liveHtml.includes('2.47 GB'));
  assert.ok(!liveHtml.includes('2 栈 · 3 网络'));

  // Three-state verification: when server confirms an empty container list ({ containers: [] }),
  // Bento shows 0 / 0 and container list shows verified empty state instead of "尚未获取到快照"
  const verifiedEmptyPresentation = resolveDockerContainersEmptyState('live', true);
  assert.equal(verifiedEmptyPresentation.state, 'verified_empty');
  assert.equal(verifiedEmptyPresentation.testId, 'docker-live-verified-empty-containers');

  const verifiedEmptyHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      executionMode: 'live',
      initialLiveSnapshot: { containers: [] },
    }),
  );
  assert.ok(verifiedEmptyHtml.includes('data-testid="docker-live-verified-empty-containers"'));
  assert.ok(verifiedEmptyHtml.includes('已连接 Docker 守护进程 · 当前暂无容器实例（0 个容器）'));
  assert.ok(!verifiedEmptyHtml.includes('尚未获取到真实 Docker 守护进程容器快照'));
  assert.ok(verifiedEmptyHtml.includes('0 / 0'));

  const demoHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, { executionMode: 'demo' }),
  );
  assert.ok(demoHtml.includes('data-testid="docker-container-row-miot_central"'));
  assert.ok(demoHtml.includes('jellyfin-hw'));
  assert.ok(demoHtml.includes('immich-server'));
});

test('DownloadWorkbench and WebdavWorkbench SSR component render: live mode hides unverified speed limits, switches, and seed connections', () => {
  const qbLiveHtml = renderToStaticMarkup(
    React.createElement(DownloadWorkbench, { providerId: 'qbittorrent', executionMode: 'live' }),
  );
  assert.ok(qbLiveHtml.includes('data-testid="download-live-empty-state"'));
  assert.ok(qbLiveHtml.includes('>未读取<'));
  assert.ok(!qbLiveHtml.includes('80 MiB/s'));
  assert.ok(!qbLiveHtml.includes('20 MiB/s'));
  assert.ok(!qbLiveHtml.includes('Ubuntu-24.04.2-live-server-arm64.iso'));

  const qbDemoHtml = renderToStaticMarkup(
    React.createElement(DownloadWorkbench, { providerId: 'qbittorrent', executionMode: 'demo' }),
  );
  assert.ok(qbDemoHtml.includes('80 MiB/s'));
  assert.ok(qbDemoHtml.includes('20 MiB/s'));
  assert.ok(qbDemoHtml.includes('Ubuntu-24.04.2-live-server-arm64.iso'));

  const webdavLiveHtml = renderToStaticMarkup(
    React.createElement(WebdavWorkbench, { executionMode: 'live' }),
  );
  assert.ok(webdavLiveHtml.includes('data-testid="webdav-live-empty-state"'));
  assert.ok(webdavLiveHtml.includes('data-testid="webdav-https-config-status"'));
  assert.ok(webdavLiveHtml.includes('data-testid="webdav-guest-config-status"'));
  assert.ok(webdavLiveHtml.includes('未读取 · 待连接'));
  assert.ok(!webdavLiveHtml.includes('家庭相册夜间同步'));

  // Verify live WebDAV form state with empty connections list does not expose seed connections
  const liveForm = createInitialWebdavTaskForm([]);
  assert.equal(liveForm.connectionId, '');
  assert.equal(liveForm.remotePath, '');
  assert.equal(canSaveWebdavTask(liveForm), false);
});

test('index.css defines all M5c workbench interactive class selectors and valid HyperGlass CSS tokens', () => {
  const currentDir = path.dirname(fileURLToPath(import.meta.url));
  const indexCss = fs.readFileSync(path.resolve(currentDir, '../index.css'), 'utf8');

  for (const requiredSelector of [
    '.hg-btn-danger',
    '.hg-btn-sm',
    '.hg-modal-danger-box',
    '.hg-segmented-group',
    '.hg-segmented-btn',
    '.hg-segmented-item.is-active',
    '.hg-segmented-btn.is-active',
    '.hg-checkbox-row',
    '.hg-checkbox-box',
    '.hg-checkbox-box.is-checked',
    '.hg-checkbox-label',
    '.hg-completed-path-list',
    '.hg-stepper-box',
    '.hg-stepper-val',
    '.hg-tabular-nums',
    '.hg-modal-close-btn',
  ]) {
    assert.ok(indexCss.includes(requiredSelector), `Expected index.css to include ${requiredSelector}`);
  }

  for (const undefinedVar of [
    '--border-glass-outer',
    '--border-glass-highlight',
    '--shadow-glass-card',
  ]) {
    assert.ok(!indexCss.includes(undefinedVar), `Expected index.css not to reference ${undefinedVar}`);
  }
});

test('M5C_PLUGIN_METADATA managed ports match adapters/<id>/spec.json 1:1', () => {
  const currentDir = path.dirname(fileURLToPath(import.meta.url));
  const adaptersRoot = path.resolve(currentDir, '../../../adapters');

  for (const meta of M5C_PLUGIN_METADATA) {
    const specPath = path.join(adaptersRoot, meta.id, 'spec.json');
    const spec = JSON.parse(fs.readFileSync(specPath, 'utf8')) as { id: string; port: number };
    assert.equal(meta.port, spec.port, `Port mismatch for ${meta.id}: expected ${spec.port}, got ${meta.port}`);
  }
});

test('each first-party plugin workbench is strictly independent with only return-to-market navigation and zero sibling tabs', () => {
  for (const meta of M5C_PLUGIN_METADATA) {
    const html = renderToStaticMarkup(
      React.createElement(
        ThemeProvider,
        null,
        React.createElement(M5cWorkbenchHost, {
          activePluginId: meta.id,
          initialExecutionMode: 'live',
          onReturnToMarket: () => undefined,
        }),
      ),
    );
    assert.ok(html.includes('data-testid="m5c-return-market-btn"'));
    assert.ok(html.includes('返回插件市场'));
    assert.ok(html.includes(meta.label));
    assert.ok(!html.includes('m5c-workbench-switcher'));
    assert.ok(!html.includes('hg-m5c-switcher-bar'));
    assert.ok(!html.includes('m5c-switch-'));
    for (const sibling of M5C_PLUGIN_METADATA) {
      if (sibling.id !== meta.id) {
        assert.ok(
          !html.includes(sibling.label),
          `Plugin ${meta.id} must not render sibling plugin tab or reference "${sibling.label}"`,
        );
      }
    }
  }
});

test('Hub store entrypoints (main.tsx and App.tsx) do not bundle or contain any individual plugin UI', () => {
  const currentDir = path.dirname(fileURLToPath(import.meta.url));
  const mainSrc = fs.readFileSync(path.resolve(currentDir, '../main.tsx'), 'utf8');
  const appSrc = fs.readFileSync(path.resolve(currentDir, '../App.tsx'), 'utf8');
  for (const src of [mainSrc, appSrc]) {
    assert.ok(!src.includes('DeviceManagerApp'), 'Hub store must not bundle DeviceManagerApp');
    assert.ok(!src.includes('M5cWorkbenchHost'), 'Hub store must not bundle M5cWorkbenchHost');
    assert.ok(!src.includes('DockerWorkbench'), 'Hub store must not bundle DockerWorkbench');
    assert.ok(!src.includes('PcBackupWorkbench'), 'Hub store must not bundle PcBackupWorkbench');
    assert.ok(!src.includes('CloudSyncWorkbench'), 'Hub store must not bundle CloudSyncWorkbench');
  }
});

test('normalizeDockerOverviewPayload and DockerWorkbench preserve restarting state, images, and composeStacks in live mode', () => {
  assert.equal(normalizeDockerOverviewPayload(null), null);
  assert.equal(normalizeDockerOverviewPayload({ containers: 'bad' }), null);

  const normalized = normalizeDockerOverviewPayload({
    containers: [
      {
        id: 'c-1',
        name: 'miot_central',
        image: 'mi/central:1.0',
        state: 'running',
        statusText: 'Up 2d',
        ports: 'host',
        cpuPercent: 1.5,
        memoryText: '32 MB',
        restartPolicy: 'always',
      },
      {
        id: 'c-2',
        name: 'jellyfin',
        image: 'jellyfin/jellyfin:latest',
        state: 'restarting',
        statusText: 'Restarting (1)',
        ports: '8096:8096/tcp',
        cpuPercent: 0,
        memoryText: '0 B',
        restartPolicy: 'unless-stopped',
      },
    ],
    images: [
      {
        id: 'sha256:112233',
        repository: 'jellyfin/jellyfin',
        tag: 'latest',
        sizeText: '950 MB',
        pulledAtMs: 1700000000000,
        createdAtMs: 1690000000000,
        pulledAtLabel: '2026-11-10 00:00 UTC',
        createdAtLabel: '7 days ago',
        inUse: true,
      },
    ],
    composeStacks: [
      { name: 'media-stack', updatedAt: 1700000000 },
      { name: '', updatedAt: 0 },
    ],
  });
  assert.ok(normalized !== null);
  assert.equal(normalized.containers[0].protectedSystem, true);
  assert.equal(normalized.containers[1].state, 'restarting');
  assert.equal(normalized.containers[1].restartPolicy, 'unless-stopped');
  assert.equal(normalized.images.length, 1);
  assert.equal(normalized.images[0].inUse, true);
  assert.deepEqual(normalized.composeStacks, [{ name: 'media-stack', updatedAt: 1700000000 }]);
  assert.deepEqual(normalized.unconfirmedComposeDeployments, []);

  const liveHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      executionMode: 'live',
      initialLiveSnapshot: normalized,
    }),
  );
  assert.ok(liveHtml.includes('◌ 重启中'));
  assert.ok(liveHtml.includes('1 个'));
  assert.ok(liveHtml.includes('已同步真实镜像快照 · 1 个使用中'));
  assert.ok(liveHtml.includes('1 栈'));
  assert.ok(liveHtml.includes('已部署栈：media-stack'));
  assert.ok(!liveHtml.includes('data-testid="docker-unconfirmed-compose-banner"'));

  const pendingNormalized = normalizeDockerOverviewPayload({
    containers: [],
    images: [],
    composeStacks: [
      { name: 'media-stack', updatedAt: 1700000100, pendingUpdate: true },
    ],
    unconfirmedComposeDeployments: [
      { name: 'fresh-stack', kind: 'create', updatedAt: 1700000200 },
      { name: 'media-stack', kind: 'update', updatedAt: 1700000300 },
    ],
  });
  assert.ok(pendingNormalized !== null);
  assert.deepEqual(pendingNormalized.composeStacks, [
    { name: 'media-stack', updatedAt: 1700000100, pendingUpdate: true },
  ]);
  assert.deepEqual(pendingNormalized.unconfirmedComposeDeployments, [
    { name: 'fresh-stack', kind: 'create', updatedAt: 1700000200 },
    { name: 'media-stack', kind: 'update', updatedAt: 1700000300 },
  ]);

  const pendingHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      executionMode: 'live',
      initialLiveSnapshot: pendingNormalized,
    }),
  );
  assert.ok(pendingHtml.includes('1 栈 · 2 待确认'));
  assert.ok(pendingHtml.includes('media-stack（有待确认更新）'));
  assert.ok(pendingHtml.includes('data-testid="docker-unconfirmed-compose-banner"'));
  assert.ok(pendingHtml.includes('fresh-stack（新建待确认）'));
  assert.ok(pendingHtml.includes('media-stack（更新待确认）'));
});

test('round3: isProtectedDockerContainer matches comma-separated aliases and resolveCreateSubfolderAttempt preserves boundary spaces while blocking traversal/DEL', () => {
  assert.equal(isProtectedDockerContainer('/helper,/miot_central'), true);
  assert.equal(isProtectedDockerContainer('sidecar, MIOT_CENTRAL '), true);
  assert.equal(isProtectedDockerContainer('helper, jellyfin'), false);

  const dirs = ['/nas/pool0/u10001/data/Photos'];
  const trailRes = resolveCreateSubfolderAttempt({
    executionMode: 'demo',
    currentPath: '/nas/pool0/u10001/data/Photos',
    customSubfolder: '2026 ',
    availableDirs: dirs,
  });
  assert.equal(trailRes.allowed, true);
  assert.equal(trailRes.nextPath, '/nas/pool0/u10001/data/Photos/2026 ');

  const leadRes = resolveCreateSubfolderAttempt({
    executionMode: 'demo',
    currentPath: '/nas/pool0/u10001/data/Photos',
    customSubfolder: ' 2026',
    availableDirs: dirs,
  });
  assert.equal(leadRes.allowed, true);
  assert.equal(leadRes.nextPath, '/nas/pool0/u10001/data/Photos/ 2026');

  for (const badSub of ['../../etc', 'a/b', 'a\\b', '.', '..', 'bad\x7fname']) {
    const badRes = resolveCreateSubfolderAttempt({
      executionMode: 'demo',
      currentPath: '/nas/pool0/u10001/data/Photos',
      customSubfolder: badSub,
      availableDirs: dirs,
    });
    assert.equal(badRes.allowed, false);
    assert.equal(badRes.nextPath, null);
    assert.deepEqual(badRes.nextDirectories, dirs);
  }

  const emptyBaseRes = resolveCreateSubfolderAttempt({
    executionMode: 'demo',
    currentPath: '',
    customSubfolder: 'ValidSub',
    availableDirs: [],
  });
  assert.equal(emptyBaseRes.allowed, false);
  assert.equal(emptyBaseRes.nextPath, null);
  assert.equal(emptyBaseRes.message, '请先选择父级目录后再新建子目录');
});

test('PcBackup folder bridge and draft job preserve trailing/leading boundary spaces without trimming', () => {
  const blankOutcome = resolvePcBackupFolderBridgeOutcome({
    ok: true,
    path: '   ',
    deviceScope: 'local_pc',
    bridgeSource: 'native_host',
  });
  assert.equal(blankOutcome.ok, false);
  assert.equal(blankOutcome.selectedPath, '');

  const noSpaceOutcome = resolvePcBackupFolderBridgeOutcome({
    ok: true,
    path: '/home/Archive',
    deviceScope: 'local_pc',
    bridgeSource: 'local_companion',
    companionToken: 'tok-1234',
  });
  const trailingSpaceOutcome = resolvePcBackupFolderBridgeOutcome({
    ok: true,
    path: '/home/Archive ',
    deviceScope: 'local_pc',
    bridgeSource: 'local_companion',
    companionToken: 'tok-1234',
  });
  assert.equal(noSpaceOutcome.ok, true);
  assert.equal(noSpaceOutcome.selectedPath, '/home/Archive');
  assert.equal(trailingSpaceOutcome.ok, true);
  assert.equal(trailingSpaceOutcome.selectedPath, '/home/Archive ');
  assert.equal(trailingSpaceOutcome.notice, '已从这台电脑选择源目录：/home/Archive ');
  assert.notEqual(noSpaceOutcome.selectedPath, trailingSpaceOutcome.selectedPath);

  const nasNoSpace = resolveCreateSubfolderAttempt({
    executionMode: 'demo',
    currentPath: '/nas/pool0/u10001/data/Photos',
    customSubfolder: 'Archive',
    availableDirs: ['/nas/pool0/u10001/data/Photos'],
  });
  const nasTrailingSpace = resolveCreateSubfolderAttempt({
    executionMode: 'demo',
    currentPath: '/nas/pool0/u10001/data/Photos',
    customSubfolder: 'Archive ',
    availableDirs: ['/nas/pool0/u10001/data/Photos'],
  });
  assert.equal(nasNoSpace.nextPath, '/nas/pool0/u10001/data/Photos/Archive');
  assert.equal(nasTrailingSpace.nextPath, '/nas/pool0/u10001/data/Photos/Archive ');

  const blankDraft = buildPcBackupDraftJob({
    sourcePath: '   ',
    nasTargetPath: '/nas/pool0/u10001/data/Photos/Archive ',
    schedule: '6h',
    executionMode: 'demo',
    nowMs: 1001,
  });
  assert.equal(blankDraft.ok, false);
  assert.equal(blankDraft.job, null);

  const draftNoSpace = buildPcBackupDraftJob({
    sourcePath: noSpaceOutcome.selectedPath,
    nasTargetPath: nasNoSpace.nextPath!,
    schedule: '6h',
    executionMode: 'demo',
    nowMs: 1002,
  });
  const draftTrailingSpace = buildPcBackupDraftJob({
    sourcePath: trailingSpaceOutcome.selectedPath,
    nasTargetPath: nasTrailingSpace.nextPath!,
    schedule: '6h',
    executionMode: 'demo',
    nowMs: 1003,
  });
  assert.equal(draftNoSpace.ok, true);
  assert.equal(draftNoSpace.job?.sourcePath, '/home/Archive');
  assert.equal(draftNoSpace.job?.nasTargetPath, '/nas/pool0/u10001/data/Photos/Archive');
  assert.equal(draftTrailingSpace.ok, true);
  assert.equal(draftTrailingSpace.job?.sourcePath, '/home/Archive ');
  assert.equal(draftTrailingSpace.job?.nasTargetPath, '/nas/pool0/u10001/data/Photos/Archive ');
  assert.ok(
    draftTrailingSpace.notice?.includes('/home/Archive  → NAS (/nas/pool0/u10001/data/Photos/Archive )') ||
      draftTrailingSpace.notice?.includes('/home/Archive  →') ||
      draftTrailingSpace.notice?.includes('/home/Archive '),
  );
  assert.equal(
    draftTrailingSpace.notice,
    '[演示模拟] 已创建 PC 备份任务：/home/Archive  → NAS (/nas/pool0/u10001/data/Photos/Archive )（仅前端交互沙箱演示，未修改真实 NAS 或云端数据）',
  );
});

test('round1 batch4: modal backdrop z-index, ShadowRoot theme/focus isolation, child modal gating, and AdaptivePicker breakpoint reset', () => {
  const currentDir = path.dirname(fileURLToPath(import.meta.url));
  const indexCss = fs.readFileSync(path.resolve(currentDir, '../index.css'), 'utf8');
  const themeSrc = fs.readFileSync(path.resolve(currentDir, '../components/ThemeProvider.tsx'), 'utf8');
  const modalStackSrc = fs.readFileSync(path.resolve(currentDir, '../components/ModalStack.tsx'), 'utf8');
  const focusHookSrc = fs.readFileSync(path.resolve(currentDir, '../components/useModalKeyboardFocus.ts'), 'utf8');
  const pickerSrc = fs.readFileSync(path.resolve(currentDir, '../components/AdaptivePicker.tsx'), 'utf8');
  const dlSrc = fs.readFileSync(path.resolve(currentDir, '../workbenches/DownloadWorkbench.tsx'), 'utf8');
  const csSrc = fs.readFileSync(path.resolve(currentDir, '../workbenches/CloudSyncWorkbench.tsx'), 'utf8');
  const wdSrc = fs.readFileSync(path.resolve(currentDir, '../workbenches/WebdavWorkbench.tsx'), 'utf8');
  const dmSrc = fs.readFileSync(path.resolve(currentDir, '../DeviceManagerApp.tsx'), 'utf8');

  const backdropMatch = indexCss.match(/\.hg-modal-backdrop\s*\{[^}]*\}/);
  assert.ok(backdropMatch !== null, 'Expected .hg-modal-backdrop CSS block');
  assert.match(backdropMatch[0], /z-index:\s*190;/, '.hg-modal-backdrop must set z-index: 190 above .hg-topbar');

  assert.ok(themeSrc.includes('themeTarget'), 'ThemeProvider must accept optional ShadowRoot themeTarget');
  assert.ok(dmSrc.includes('themeTarget={context?.shadowHost}'), 'DeviceManagerApp must isolate ThemeProvider via shadowHost');

  assert.ok(modalStackSrc.includes('rootNodeRef'), 'ModalStackHost must preserve owning ShadowRoot across close');
  assert.ok(modalStackSrc.includes('currentRoot.activeElement'), 'ModalStackHost Tab trap must check ShadowRoot activeElement');

  assert.ok(focusHookSrc.includes('rootNodeRef'), 'useModalKeyboardFocus must cache owning ShadowRoot across close');
  assert.ok(
    focusHookSrc.includes("currentRoot && 'activeElement' in currentRoot"),
    'useModalKeyboardFocus must check ShadowRoot activeElement before focusing fallback',
  );

  assert.ok(pickerSrc.includes('composedPath'), 'AdaptivePicker outside-click must use composedPath for ShadowRoot');
  assert.ok(
    pickerSrc.includes('cancelMobilePickerDraft(prev)'),
    'AdaptivePicker must reset open desktop/mobile draft when crossing 640px breakpoint',
  );

  assert.ok(dlSrc.includes('restoreNewTaskTriggerFocus'), 'DownloadWorkbench must restore trigger focus on close');
  assert.ok(dlSrc.includes('disabled: folderModalOpen'), 'DownloadWorkbench must gate parent modal focus trap while child folder modal is open');
  assert.ok(
    csSrc.includes('disabled: folderPickerTarget !== null') &&
      csSrc.includes("aria-modal={folderPickerTarget === null ? 'true' : undefined}"),
    'CloudSyncWorkbench must gate parent modal while FolderBrowserModal is open',
  );
  assert.ok(
    wdSrc.includes('restoreTaskTriggerFocus') && wdSrc.includes('disabled: folderPickerTarget !== null'),
    'WebdavWorkbench must restore trigger focus and gate parent modal while child modal is open',
  );
});

test('round2 batch3: frontend ShadowRoot canvas/font, Docker overview route/session, CloudSync live guards, empty FolderBrowserModal, and Escape layer isolation', () => {
  const currentDir = path.dirname(fileURLToPath(import.meta.url));
  const indexCss = fs.readFileSync(path.resolve(currentDir, '../index.css'), 'utf8');
  const appSrc = fs.readFileSync(path.resolve(currentDir, '../App.tsx'), 'utf8');
  const modalStackSrc = fs.readFileSync(path.resolve(currentDir, '../components/ModalStack.tsx'), 'utf8');
  const pickerSrc = fs.readFileSync(path.resolve(currentDir, '../components/AdaptivePicker.tsx'), 'utf8');
  const csSrc = fs.readFileSync(path.resolve(currentDir, '../workbenches/CloudSyncWorkbench.tsx'), 'utf8');

  // CSS canvas + font stack on :host, .hg-app-shell, and .managed-plugin-host, plus ThemeProvider cross-root sync
  const themeSrc = fs.readFileSync(path.resolve(currentDir, '../components/ThemeProvider.tsx'), 'utf8');
  assert.ok(themeSrc.includes('hg-theme-change') && themeSrc.includes("window.addEventListener('storage'"));
  const hostRule = indexCss.match(/:host\s*\{[^}]*\}/);
  assert.ok(hostRule && hostRule[0].includes('var(--bg-canvas') && hostRule[0].includes('Plus Jakarta Sans'));
  const appShellRule = indexCss.match(/\.hg-app-shell\s*\{[^}]*\}/);
  assert.ok(appShellRule && appShellRule[0].includes('var(--bg-canvas)') && appShellRule[0].includes('Plus Jakarta Sans'));
  const managedHostRule = indexCss.match(/\.managed-plugin-host\s*\{[^}]*\}/);
  assert.ok(managedHostRule && managedHostRule[0].includes('var(--bg-ambient-1') && managedHostRule[0].includes('Plus Jakarta Sans'));

  // AdaptivePicker registers desktop popover in activeTransientModalStack & ModalStack decouples autofocus from busy
  assert.ok(pickerSrc.includes('registerTransientModalLayer') && pickerSrc.includes('isTransientModalLayerTop'));
  assert.ok(modalStackSrc.includes('busyRef') && modalStackSrc.includes('[topModalId]'));

  // App.tsx fetchCatalog uses sequence + AbortController + sessionTokenRef (no sessionToken dependency loop)
  assert.ok(
    appSrc.includes('catalogSeqRef') && appSrc.includes('catalogAbortRef') && appSrc.includes('sessionTokenRef'),
  );

  // Docker overview request resolution handles /dockerctl without trailing slash, Windows drive prefix, Hub proxy & X-Dockerctl-Session
  assert.deepEqual(
    resolveDockerctlOverviewRequestTarget('/C:/plugin/10001/dockerctl', '__COMMUNITY_BASE_PATH__', '__SESSION_TOKEN__'),
    {
      basePath: '/plugin/10001/dockerctl',
      url: '/plugin/10001/dockerctl/api/overview',
      headers: { Accept: 'application/json' },
    },
  );
  assert.deepEqual(
    resolveDockerctlOverviewRequestTarget(
      '/index.html',
      '/C:/plugin/10001/pluginhub/apps/dockerctl/',
      'dk-sess-123',
    ),
    {
      basePath: '/plugin/10001/pluginhub/apps/dockerctl',
      url: '/plugin/10001/pluginhub/apps/dockerctl/api/overview',
      headers: { Accept: 'application/json', 'X-Dockerctl-Session': 'dk-sess-123' },
    },
  );
  assert.equal(resolveDockerctlOverviewRequestTarget('/', '__COMMUNITY_BASE_PATH__', 'dk-sess-123'), null);

  // FolderBrowserModal empty directory list in live mode renders explicit empty placeholder and disables subfolder creation
  const emptyFolderHtml = renderToStaticMarkup(
    React.createElement(FolderBrowserModal, {
      modalId: 'test-empty-folder',
      title: '选择 NAS 目录',
      storageLabel: '小米 NAS',
      directories: [],
      initialPath: '',
      executionMode: 'live',
      onCancel: () => undefined,
      onConfirm: () => undefined,
    }),
  );
  assert.ok(emptyFolderHtml.includes('未选择目录'));
  assert.ok(emptyFolderHtml.includes('data-testid="folder-browser-empty-list"'));

  // CloudSyncWorkbench live mode gates rescan_qr and qr_refresh before mutating into demo QR state
  const liveCloudHtml = renderToStaticMarkup(
    React.createElement(CloudSyncWorkbench, {
      providerId: '115sync',
      executionMode: 'live',
    }),
  );
  assert.ok(liveCloudHtml.includes('data-testid="cloudsync-workbench-115sync"'));
  assert.ok(
    csSrc.includes("if (action === 'rescan_qr') {\n      if (executionMode === 'live')") ||
      csSrc.includes("if (action === 'rescan_qr') {\r\n      if (executionMode === 'live')"),
  );
  assert.ok(csSrc.includes('刷新${providerMeta.providerName}扫码授权码'));
});

test('round1 self-audit: Docker live compose/logs isolation, non-finite overview clamp, empty NAS dirs, and Hub App 401/logout controls', () => {
  const currentDir = path.dirname(fileURLToPath(import.meta.url));
  const appSrc = fs.readFileSync(path.resolve(currentDir, '../App.tsx'), 'utf8');
  const dkSrc = fs.readFileSync(path.resolve(currentDir, '../workbenches/DockerWorkbench.tsx'), 'utf8');
  const m5cSrc = fs.readFileSync(path.resolve(currentDir, './m5cWorkbenches.ts'), 'utf8');

  // 1. Live DockerWorkbench starts with empty Compose YAML and disabled deploy button
  const dkLiveHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      executionMode: 'live',
      initialLiveSnapshot: {
        containers: [],
        images: [],
        composeStacks: [],
        unconfirmedComposeDeployments: [],
      },
    }),
  );
  assert.ok(!dkLiveHtml.includes('media-stack'));
  assert.ok(!dkLiveHtml.includes('jellyfin-hw'));
  assert.ok(dkSrc.includes('/api/containers/logs'));
  assert.ok(!dkSrc.includes('[2026-11-09 08:15:02]') || dkSrc.includes("executionMode === 'demo'"));

  // 2. normalizeDockerOverviewPayload clamps non-finite numeric fields to 0
  const clamped = normalizeDockerOverviewPayload({
    containers: [
      {
        id: 'c1',
        name: 'web1',
        image: 'nginx:1.25',
        state: 'running',
        cpuPercent: Number.NaN,
      },
    ],
    images: [
      {
        id: 'sha256:1',
        repository: 'nginx',
        tag: '1.25',
        pulledAtMs: Number.POSITIVE_INFINITY,
        createdAtMs: Number.NaN,
      },
    ],
    composeStacks: [{ name: 'st1', updatedAt: Number.NaN }],
    unconfirmedComposeDeployments: [{ name: 'st2', kind: 'create', updatedAt: Number.POSITIVE_INFINITY }],
  });
  assert.ok(clamped !== null);
  assert.equal(clamped.containers[0].cpuPercent, 0);
  assert.equal(clamped.images[0].pulledAtMs, 0);
  assert.equal(clamped.images[0].createdAtMs, 0);
  assert.equal(clamped.composeStacks[0].updatedAt, 0);
  assert.equal(clamped.unconfirmedComposeDeployments[0].updatedAt, 0);

  // 3. EMPTY_NAS_DIRECTORIES constant & Hub App.tsx 401 session reset + LAN logout button
  assert.ok(m5cSrc.includes('export const EMPTY_NAS_DIRECTORIES'));
  assert.ok(appSrc.includes('const clearAuthSession'));
  assert.ok(appSrc.includes('resp.status === 401'));
  assert.ok(appSrc.includes('id="lanLogoutBtn"'));
  assert.ok(appSrc.includes("hubUrl('api/auth/logout')"));
});


test('PCBackup companion bridge distinguishes cancel, 429 rate-limit, 503 picker-unavailable, and payload.ok===false', () => {
  // 1. User cancelled native folder dialog (HTTP 200 { ok: false, cancelled: true, deviceScope: "local_pc" })
  const cancelledOutcome = resolvePcBackupFolderBridgeOutcome({
    ok: false,
    cancelled: true,
    path: null,
    deviceScope: 'local_pc',
    bridgeSource: 'local_companion',
    status: 200,
    companionToken: 'tok-1234',
  });
  assert.equal(cancelledOutcome.ok, false);
  assert.equal(cancelledOutcome.cancelled, true);
  assert.equal(cancelledOutcome.error, null);
  assert.equal(cancelledOutcome.notice, '已取消本机目录选择');

  // 2. Cancelled with deviceScope="nas" still fails closed as NAS rejection
  const nasCancelled = resolvePcBackupFolderBridgeOutcome({
    ok: false,
    cancelled: true,
    path: null,
    deviceScope: 'nas',
    bridgeSource: 'local_companion',
    status: 200,
    companionToken: 'tok-1234',
  });
  assert.equal(nasCancelled.ok, false);
  assert.notEqual(nasCancelled.cancelled, true);
  assert.ok(nasCancelled.error?.includes('deviceScope="nas"'));

  // 3. HTTP 429 COMPANION_RATE_LIMITED reports rate-limit wait time instead of unreachable
  const rateLimited = resolvePcBackupFolderBridgeOutcome({
    ok: false,
    status: 429,
    errorCode: 'COMPANION_RATE_LIMITED',
    retryAfterSec: 42,
    deviceScope: 'local_pc',
    bridgeSource: 'local_companion',
    companionToken: 'tok-1234',
  });
  assert.equal(rateLimited.ok, false);
  assert.ok(rateLimited.error?.includes('HTTP 429'));
  assert.ok(rateLimited.error?.includes('42 秒'));

  // 4. HTTP 503 FOLDER_PICKER_UNAVAILABLE surfaces picker unavailability instead of unreachable
  const pickerUnavailable = resolvePcBackupFolderBridgeOutcome({
    ok: false,
    status: 503,
    errorCode: 'FOLDER_PICKER_UNAVAILABLE',
    errorMessage: '桌面目录选择器当前不可用（请检查桌面环境或 tkinter 支持）',
    deviceScope: 'local_pc',
    bridgeSource: 'local_companion',
    companionToken: 'tok-1234',
  });
  assert.equal(pickerUnavailable.ok, false);
  assert.ok(pickerUnavailable.error?.includes('桌面目录选择器当前不可用'));

  // 5. PcBackupWorkbench source enforces payloadOk === true alongside res.ok and handles cancelled cleanly
  const pcbSrc = fs.readFileSync(
    path.resolve(process.cwd(), 'frontend/src/workbenches/PcBackupWorkbench.tsx'),
    'utf8',
  );
  assert.ok(pcbSrc.includes('ok: res.ok && payloadOk === true'));
  assert.ok(pcbSrc.includes('if (outcome.cancelled)'));
});

test('resolveWorkbenchRuntimeContext handles native, proxy, LAN, Windows paths, and rejects unsafe targets', async () => {
  const { PLUGIN_SESSION_HEADER_MAP, resolveWorkbenchRuntimeContext } = await import(
    './workbenchClient'
  );

  const makeDoc = (tags: Record<string, string>) =>
    ({
      querySelector(selector: string) {
        const m = selector.match(/meta\[name="([^"]+)"\]/);
        if (!m || !(m[1] in tags)) {
          return null;
        }
        return { content: tags[m[1]] };
      },
    }) as unknown as Document;

  const metaCtx = resolveWorkbenchRuntimeContext(
    'dockerctl',
    makeDoc({
      'plugin-base-path': '/plugin/10001/pluginhub/apps/dockerctl/',
      'plugin-market-path': '/plugin/10001/pluginhub',
      'csrf-token': 'csrf-abc',
      'session-token': 'sess-xyz',
    }),
    { pathname: '/index.html' },
  );
  assert.deepEqual(metaCtx, {
    pluginId: 'dockerctl',
    basePath: '/plugin/10001/pluginhub/apps/dockerctl',
    marketPath: '/plugin/10001/pluginhub/',
    sessionToken: 'sess-xyz',
    csrfToken: 'csrf-abc',
    sessionHeaderName: 'X-Dockerctl-Session',
  });

  const placeholderDoc = makeDoc({
    'plugin-base-path': '__COMMUNITY_BASE_PATH__',
    'plugin-market-path': '__PLUGIN_MARKET_PATH__',
    'csrf-token': 'c1',
    'session-token': 's1',
  });
  const winCtx = resolveWorkbenchRuntimeContext('115sync', placeholderDoc, {
    pathname: '/C:/plugin/u10001/115sync/index.html',
  });
  assert.deepEqual(winCtx, {
    pluginId: '115sync',
    basePath: '/plugin/u10001/115sync',
    marketPath: '/plugin/u10001/pluginhub/',
    sessionToken: 's1',
    csrfToken: 'c1',
    sessionHeaderName: 'X-115sync-Session',
  });

  const lanCtx = resolveWorkbenchRuntimeContext('motrix', placeholderDoc, {
    pathname: '/apps/motrix/index.html',
  });
  assert.equal(lanCtx?.basePath, '/apps/motrix');
  assert.equal(lanCtx?.marketPath, '/');
  assert.equal(lanCtx?.sessionHeaderName, 'X-Motrix-Session');

  const nativeWebdav = resolveWorkbenchRuntimeContext('webdav', placeholderDoc, {
    pathname: '/plugin/10001/webdav/',
  });
  assert.equal(nativeWebdav?.basePath, '/plugin/10001/webdav');
  assert.equal(nativeWebdav?.marketPath, '/plugin/10001/pluginhub/');

  // Reject traversal, protocol-relative, and cross-origin paths
  assert.equal(
    resolveWorkbenchRuntimeContext(
      'pcbackup',
      makeDoc({ 'plugin-base-path': '/apps/pcbackup/../etc' }),
      { pathname: '/' },
    ),
    null,
  );
  assert.equal(
    resolveWorkbenchRuntimeContext(
      'pcbackup',
      makeDoc({ 'plugin-base-path': '//evil.example/apps/pcbackup' }),
      { pathname: '/' },
    ),
    null,
  );
  assert.equal(
    resolveWorkbenchRuntimeContext(
      'pcbackup',
      makeDoc({ 'plugin-base-path': 'https://evil.example/apps/pcbackup' }),
      { pathname: '/' },
    ),
    null,
  );

  // Verify all 7 M5c plugins have distinct session headers
  const expectedHeaders: Record<string, string> = {
    dockerctl: 'X-Dockerctl-Session',
    pcbackup: 'X-Pcbackup-Session',
    webdav: 'X-Webdav-Session',
    qbittorrent: 'X-Qbittorrent-Session',
    motrix: 'X-Motrix-Session',
    '115sync': 'X-115sync-Session',
    aliyundrivesync: 'X-Aliyundrivesync-Session',
  };
  assert.deepEqual(PLUGIN_SESSION_HEADER_MAP, expectedHeaders);
});

test('encodeQrMatrix produces valid square ISO-18004 matrices and rejects invalid payloads', async () => {
  const { encodeQrMatrix } = await import('./qrSvg');

  assert.equal(encodeQrMatrix(''), null);
  assert.equal(encodeQrMatrix('https://example.invalid/' + 'a'.repeat(400)), null);

  const matrix = encodeQrMatrix('https://qrcodeapi.115.com/api/1.0/web/1.0/token?uid=demo-2026');
  assert.ok(matrix !== null);
  assert.ok(matrix.length >= 21);
  assert.equal((matrix.length - 17) % 4, 0);
  for (const row of matrix) {
    assert.equal(row.length, matrix.length);
  }
  // Top-left 7x7 finder pattern invariants
  assert.equal(matrix[0][0], true);
  assert.equal(matrix[0][6], true);
  assert.equal(matrix[1][1], false);
  assert.equal(matrix[3][3], true);
  assert.equal(matrix[6][6], true);
  // EC-M, byte mode, mask 2: independently generated reference for the URL above.
  const { createHash } = await import('node:crypto');
  const rows = matrix.map((row) => row.map(Number).join('')).join('\n');
  assert.equal(createHash('sha256').update(rows).digest('hex'),
    '41b8151336da64146ec72b1c1c4b2f0fb2199caad3b828f9d1cbcf32a2c365ef');
});

test('mergeDirectoryOptions preserves parent/sibling paths during drilldown and keeps newly created paths', () => {
  const initial = ['/data/share', '/data/share/Backups', '/data/share/Photos'];
  const drilled = mergeDirectoryOptions(initial, ['/data/share/Backups', '/data/share/Backups/2026']);
  assert.deepEqual(drilled, [
    '/data/share',
    '/data/share/Backups',
    '/data/share/Photos',
    '/data/share/Backups/2026',
  ]);

  // Even if server directories response is capped and omits the created subfolder, preservePaths keeps it.
  const afterMkdir = mergeDirectoryOptions(drilled, ['/data/share/Backups'], {
    preservePaths: ['/data/share/Backups/z_new_archive'],
  });
  assert.equal(afterMkdir.includes('/data/share'), true);
  assert.equal(afterMkdir.includes('/data/share/Backups/z_new_archive'), true);
});

test('Step 2: inline Shadow DOM runtime context overrides meta tags, resolves assetBase, and cleans up cleanly', () => {
  try {
    setInlineWorkbenchRuntimeContext('dockerctl', {
      pluginId: 'dockerctl',
      basePath: '/plugin/10001/pluginhub/apps/dockerctl/',
      marketPath: '/plugin/10001/pluginhub/',
      sessionToken: 'inline-docker-session',
      csrfToken: 'inline-docker-csrf',
      sessionHeaderName: 'X-Dockerctl-Session',
      assetBase: 'https://127.0.0.1:24443/plugin/10001/pluginhub/',
    });
    const resolved = resolveWorkbenchRuntimeContext('dockerctl');
    assert.ok(resolved);
    assert.equal(resolved.basePath, '/plugin/10001/pluginhub/apps/dockerctl');
    assert.equal(resolved.sessionToken, 'inline-docker-session');
    assert.equal(resolved.csrfToken, 'inline-docker-csrf');
    assert.equal(resolved.assetBase, 'https://127.0.0.1:24443/plugin/10001/pluginhub/');
    assert.equal(
      buildEndpointUrl(resolved.basePath, '/api/overview', resolved.assetBase),
      'https://127.0.0.1:24443/plugin/10001/pluginhub/apps/dockerctl/api/overview',
    );
  assert.equal(
    buildEndpointUrl('/plugin/10001/pluginhub/apps/dockerctl', '/api/overview', 'file:///C:/index.html'),
    '/plugin/10001/pluginhub/apps/dockerctl/api/overview',
  );
  } finally {
    setInlineWorkbenchRuntimeContext('dockerctl', null);
  }
  assert.equal(resolveWorkbenchRuntimeContext('dockerctl'), null);
});

test('normalizeDockerComposeEnginePayload preserves managedTrusted and managedUntrustedReason flags', () => {
  const untrusted = normalizeDockerComposeEnginePayload({
    available: false,
    source: 'missing',
    version: '',
    managedInstalled: true,
    managedTrusted: false,
    managedUntrustedReason: '受管 Compose 二进制 SHA-256 未匹配官方可信摘要',
    canUninstallManaged: true,
    binaryPath: '',
    managedBinaryPath: '/data/plugin/dockerctl/bin/docker-compose',
  });
  assert.ok(untrusted);
  assert.equal(untrusted.managedInstalled, true);
  assert.equal(untrusted.managedTrusted, false);
  assert.equal(
    untrusted.managedUntrustedReason,
    '受管 Compose 二进制 SHA-256 未匹配官方可信摘要',
  );
  assert.equal(untrusted.canUninstallManaged, true);
});
