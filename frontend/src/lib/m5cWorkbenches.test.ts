import assert from 'node:assert/strict';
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
  executeCloudLogoutSuccess,
  filterDownloadTasks,
  getActiveAccountTasks,
  getCloudExceptionPresentation,
  getCloudLogoutModalPresentation,
  isProtectedDockerContainer,
  openChangeAppIdFlow,
  openCloudLogoutModal,
  openMobilePickerDraft,
  PC_BACKUP_MOBILE_GUIDANCE_TEXT,
  PC_BACKUP_STEP_1_TITLE,
  resolvePcBackupSourceStepMode,
  resolveTaskProgressPresentation,
  resolveVerifyAppIdFailure,
  resolveVerifyAppIdSuccess,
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

test('Type B Task Completion ProgressBar stays blue at 95% and 100% confirming, turns green only when confirmed', () => {
  const p95 = resolveTaskProgressPresentation(95, false, 'transferring');
  assert.equal(p95.tone, 'primary');
  assert.equal(p95.statusText, '95%');

  const p100Unconfirmed = resolveTaskProgressPresentation(100, false, 'confirming');
  assert.equal(p100Unconfirmed.tone, 'primary');
  assert.equal(p100Unconfirmed.statusText, '已传输 100% · 正在确认');
  assert.equal(p100Unconfirmed.isIndeterminateConfirm, true);

  const pCompleted = resolveTaskProgressPresentation(100, true, 'completed');
  assert.equal(pCompleted.tone, 'success');
  assert.equal(pCompleted.statusText, '已完成');
});

test('WebDAV task form direction toggle swaps route summary endpoints while connection change resets remote path', () => {
  let form = createInitialWebdavTaskForm(SEED_WEBDAV_CONNECTIONS);
  form = setWebdavDirectoryPath(form, 'nas', '/MiShare/Photos');
  form = setWebdavDirectoryPath(form, 'remote', '/Backup/Photos');

  const uploadRoute = computeWebdavRouteSummary(form, SEED_WEBDAV_CONNECTIONS);
  assert.equal(uploadRoute.source, 'NAS (/MiShare/Photos)');
  assert.equal(uploadRoute.destination, '家庭备份盘 (/Backup/Photos)');
  assert.equal(canSaveWebdavTask(form), true);

  // Direction toggle only swaps source/destination, preserving both paths
  const downloadForm = setWebdavDirection(form, 'download');
  assert.equal(downloadForm.nasPath, '/MiShare/Photos');
  assert.equal(downloadForm.remotePath, '/Backup/Photos');
  const downloadRoute = computeWebdavRouteSummary(downloadForm, SEED_WEBDAV_CONNECTIONS);
  assert.equal(downloadRoute.source, '家庭备份盘 (/Backup/Photos)');
  assert.equal(downloadRoute.destination, 'NAS (/MiShare/Photos)');

  // Connection switch preserves task name, direction, NAS path, and schedule, but resets remotePath
  const switchedForm = setWebdavConnection(form, 'conn-work', SEED_WEBDAV_CONNECTIONS);
  assert.equal(switchedForm.name, form.name);
  assert.equal(switchedForm.direction, 'upload');
  assert.equal(switchedForm.nasPath, '/MiShare/Photos');
  assert.equal(switchedForm.schedule, '6h');
  assert.equal(switchedForm.remotePath, '');
  assert.equal(switchedForm.remotePlaceholder, '请选择工作盘中的目录');
  assert.equal(canSaveWebdavTask(switchedForm), false);

  const switchedRoute = computeWebdavRouteSummary(switchedForm, SEED_WEBDAV_CONNECTIONS);
  assert.equal(switchedRoute.source, 'NAS (/MiShare/Photos)');
  assert.equal(switchedRoute.destination, '待选择');

  const reselectedForm = setWebdavDirectoryPath(switchedForm, 'remote', '/Projects/2026');
  assert.equal(canSaveWebdavTask(reselectedForm), true);
  assert.equal(
    computeWebdavRouteSummary(reselectedForm, SEED_WEBDAV_CONNECTIONS).destination,
    '工作盘 (/Projects/2026)',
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

test('PCBackup Step 1 title and cross-device mobile guidance vs desktop local folder picker', () => {
  assert.equal(PC_BACKUP_STEP_1_TITLE, '1 · 选择这台电脑上的源目录');
  assert.equal(
    PC_BACKUP_MOBILE_GUIDANCE_TEXT,
    '请在要备份的电脑上打开桌面客户端，选择源目录',
  );
  assert.equal(resolvePcBackupSourceStepMode(false), 'desktop_local_picker');
  assert.equal(resolvePcBackupSourceStepMode(true), 'mobile_cross_device_notice');
});

test('qBittorrent task status filter correctly filters 4 categories', () => {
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
      savePath: '/MiShare/Downloads',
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
      savePath: '/MiShare/Downloads',
      peersText: '0/12',
    },
  ];
  assert.equal(filterDownloadTasks(tasks, 'all').length, 2);
  assert.equal(filterDownloadTasks(tasks, 'downloading').length, 1);
  assert.equal(filterDownloadTasks(tasks, 'completed').length, 1);
  assert.equal(filterDownloadTasks(tasks, 'stopped').length, 0);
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
  assert.ok(level2.formattedCompletedPaths.includes('NAS · /MiShare/Photos'));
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
