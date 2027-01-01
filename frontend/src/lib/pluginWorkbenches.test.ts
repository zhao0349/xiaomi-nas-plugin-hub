import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { AccountLoginModal, activeQrImage, LoginRequestGate, passwordAttemptRecovery, pollQrLoginStatus, pollTwofaPushStatus, preserveTwofaCodeAfterSelect, startLoginStatusPolling, twofaChannelShortLabel, twofaResendDeadline } from '../workbenches/micloudbackup/AccountModals.tsx';
import { MiCloudApiError } from '../workbenches/micloudbackup/client.ts';
import { fileURLToPath } from 'node:url';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { resolvePickerPortalTarget } from '../components/AdaptivePicker.tsx';
import { FolderBrowserModal } from '../components/FolderBrowserModal.tsx';
import { HyperGlassCheckbox } from '../components/HyperGlassCheckbox.tsx';
import { HyperGlassNumberInput } from '../components/HyperGlassNumberInput.tsx';
import { HyperGlassRadio } from '../components/HyperGlassRadio.tsx';
import { HyperGlassTextarea } from '../components/HyperGlassTextarea.tsx';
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
import { MobilePickerSheet } from '../components/MobilePickerSheet.tsx';
import { TimePicker } from '../components/TimePicker.tsx';
import {
  WHEEL_ROW_HEIGHT,
  WheelColumn,
  WheelGroup,
  resolveWheelIndexFromScrollTop,
  resolveWheelRowDistance,
} from '../components/WheelPicker.tsx';
import {
  formatTimeDisplay,
  isValidTimePart,
  normalizeTimeParts,
  resolveTimeWheelInitialParts,
  serializeTimeParts,
  splitTimeParts,
} from './timePickerState.ts';
import { CloudSyncWorkbench, hasActiveCloudSyncTasks } from '../workbenches/CloudSyncWorkbench.tsx';
import {
  DEFAULT_DOCKER_LOG_TAIL,
  DOCKER_LOG_MAX_LINES,
  DOCKER_LOG_TAIL_OPTIONS,
  DockerWorkbench,
  appendDockerLogLines,
  appendDockerLogLinesDetailed,
  applyDockerLogsPollSuccess,
  buildDockerLogsApiPath,
  canExportDockerLogs,
  filterDockerLogLines,
  formatDockerLogFilename,
  formatDockerLogLines,
  normalizeDockerContainersList,
  normalizeDockerImagesList,
  resolveDockerContainerRemoveEligibility,
  resolveDockerTabRefreshScope,
} from '../workbenches/DockerWorkbench.tsx';
import { DownloadWorkbench } from '../workbenches/DownloadWorkbench.tsx';
import {
  computeDirectoryConflicts,
  computeIntraTaskPrivateConflict,
  computeTaskOverlaps,
  formatOverlapLabelPreview,
  normalizeLogicalPath,
  pathsOverlap,
} from '../workbenches/micloudbackup/overlap.ts';
import {
  computeLatestVerifyRunMarker,
  formatRepairFeedbackMessage,
  formatVerifyEnqueueNotice,
  getVerifyActionConsequence,
  getVerifyCauseGuidance,
  getVerifyRemainingAnomalyCount,
  getVerifySummaryFingerprint,
  resolveRepairActionCopy,
  resolveVerifyEmptySummary,
  sanitizeVerifyErrorMessage,
  shouldReloadVerifyReport,
  VerifyModal,
} from '../workbenches/micloudbackup/VerifyModal.tsx';
import {
  classifyRunStatusBucket,
  deriveAccountFilterState,
  dirPresetLabel,
  filterRunsByAccount,
  filterRunsByStatus,
  filterTasksByAccount,
  formatBatchTaskActionToast,
  formatCompactTimestamp,
  formatIsoTimestamp,
  formatRecorderCategoriesSummary,
  formatTimestamp,
  invertTaskSelection,
  normalizeRunHistoryLimit,
  pruneTaskSelection,
  realtimeStatusMeta,
  runStatusMeta,
  recorderCategoryLabel,
  resolveBatchToolbarMode,
  shouldAllowRunMessageExpand,
  taskTypeLabel,
  toggleTaskSelection,
  triggerLabel,
  type MiCloudAccountSummary,
  type MiCloudRunRecord,
  type MiCloudTaskSummary,
} from '../workbenches/micloudbackup/types.ts';
import { isPrivateDirectoryNotEmptyMessage } from '../workbenches/micloudbackup/TaskModal.tsx';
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
  resolveWorkbenchRuntimeContext,
  setInlineWorkbenchRuntimeContext,
} from './workbenchClient';
import {
  HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS,
  HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS,
  HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC,
  HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC,
  STANDALONE_WORKBENCH_PLUGIN_IDS,
  buildDefaultLanHttpsNasUrl,
  buildDockerComposeStackRows,
  buildDockerNetworkRemovePayload,
  buildHostPrivilegeChallengeTriplet,
  createDockerWizardFileImportController,
  filterSelectedContainerIds,
  formatComposeStackUpdatedAt,
  formatDockerCpuLimit,
  formatDockerMemoryLimit,
  isDockerComposeEngineHealthy,
  isDownloadEngineHealthy,
  normalizeDockerContainerConfigSpec,
  parseImportedDockerContainerConfigJson,
  resolveDockerComposeEnginePresentation,
  shouldConfirmComposeStackNameSwitch,
  validateDockerResourceLimitInput,
  validateDockerWizardBasicStep,
  type DockerWizardFileReaderLike,
  canSubmitHostPrivilegeRequest,
  canSubmitHostPrivilegeRevoke,
  cancelMobilePickerDraft,
  canSaveWebdavTask,
  computeChallengeRemainingSec,
  computeHostPrivilegePendingDeadlineMs,
  computeHostPrivilegePendingRemainingSec,
  computeScrollTargetTop,
  computeDesktopPopoverLayout,
  computeWebdavRouteSummary,
  findEnabledPickerIndex,
  confirmMobilePickerDraft,
  createInitialCloudSyncState,
  createInitialDownloadSpeedStatus,
  createInitialWebdavTaskForm,
  measureDesktopPopoverContainerCoords,
  resolveDesktopPopoverFixedContainer,
  DEFAULT_PCBACKUP_RETENTION_POLICY,
  DOCKER_RESTART_POLICY_OPTIONS,
  executeBatchDownloadSubmission,
  executeBulkDownloadActionBatches,
  executeCloudLogoutRecoveryAction,
  executeCloudLogoutSuccess,
  extractWebdavUrlOrigin,
  filterAndSortDownloadTasks,
  filterDownloadTasks,
  formatBackendUnavailableMessage,
  formatDownloadDeleteNotice,
  formatDownloadOrphanClearNotice,
  formatDownloadOrphanSummary,
  formatPcBackupRetentionLabel,
  formatRemainingPairingSeconds,
  getActiveAccountTasks,
  getCloudExceptionPresentation,
  getCloudLogoutModalPresentation,
  buildPcBackupDeviceDisplayLabels,
  getSelectableDevices,
  getSelectableSourcesForDevice,
  hasActiveDownloadTasks,
  hourGridToScheduleWindows,
  inferDownloadTaskName,
  isHostPrivilegeChallengeInvalidatedError,
  isProtectedDockerContainer,
  isTopTransientModalLayer,
  mergeDirectoryOptions,
  mergeDownloadSpeedStatusSnapshot,
  mergeUnconfirmedDownloadItems,
  normalizeDockerComposeEnginePayload,
  normalizeDockerHostPrivilegeChallenge,
  normalizeDockerHostPrivilegePayload,
  normalizeDockerNetworksPayload,
  normalizeDockerComposeStackDetail,
  normalizeDockerOverviewPayload,
  normalizeDockerVolumesPayload,
  normalizeDownloadEngineStatusPayload,
  normalizeDownloadOrphanTasks,
  normalizeDownloadSpeedSchedule,
  parseBatchDownloadUris,
  parseDownloadSizeBytes,
  computeSettledDownloadUris,
  reconcileUnconfirmedDownloadItemsAfterRefresh,
  recordConfirmedTaskIdsOnUnconfirmedItems,
  removeSettledDownloadUrisFromInput,
  type UnconfirmedDownloadSubmitItem,
  scheduleWindowsToHourGrid,
  searchDownloadTasks,
  sortDownloadTasks,
  openChangeAppIdFlow,
  openCloudLogoutModal,
  openMobilePickerDraft,
  parseContainerUpgradeConfirmPayload,
  needsNewComposeDigestConfirmation,
  parseHostPrivilegeConfirmPayload,
  PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE,
  PCBACKUP_RETENTION_MODE_OPTIONS,
  pushTransientModalLayer,
  removeTransientModalLayer,
  resolveDockerContainerUpgradeEligibility,
  resolveDockerContainersEmptyState,
  resolveDownloadDeleteModalModel,
  resolveDownloadTaskCardModel,
  resolvePcBackupJobPresentation,
  resolveTaskProgressPresentation,
  resolveVerifyAppIdFailure,
  resolveWebdavEditPasswordPolicy,
  safeDecodeUriComponent,
  setCloudLogoutWipeOption,
  setWebdavConnection,
  setWebdavDirection,
  setWebdavDirectoryPath,
  sortDockerImages,
  startVerifyAppId,
  stepNumberInputValue,
  stepWheelIndex,
  updateMobilePickerDraft,
  validateCreateSubfolderInput,
  validateDockerNetworkCreateInput,
  validateDockerVolumeCreateName,
  formatCloudSyncBytes,
  formatCloudSyncTaskRuleSummary,
  normalizeCloudSyncExtensions,
  parseCloudSyncRuleList,
  type WebdavConnection,
} from './pluginWorkbenches.ts';

test('picker keyboard lookup skips disabled rows and reports no selectable row', () => {
  const options = [{ disabled: true }, {}, { disabled: true }, {}, { disabled: true }];
  assert.equal(findEnabledPickerIndex(options, 0, 1), 1); // Home
  assert.equal(findEnabledPickerIndex(options, options.length - 1, -1), 3); // End
  assert.equal(findEnabledPickerIndex(options, 2, 1), 3);
  assert.equal(findEnabledPickerIndex(options, 2, -1), 1);
  assert.equal(findEnabledPickerIndex(options, 4, 1), -1);
  assert.equal(findEnabledPickerIndex(options, 0, -1), -1);
  assert.equal(findEnabledPickerIndex([{ disabled: true }], 0, 1), -1);
  assert.equal(findEnabledPickerIndex([], 0, 1), -1);
});

test('AdaptivePicker wheel step, mobile draft, and confirming ProgressBar presentation', () => {
  assert.equal(stepWheelIndex(5, 0, -1), 0);
  assert.equal(stepWheelIndex(5, 2, 1), 3);

  let draft = updateMobilePickerDraft(openMobilePickerDraft<string>('1h'), '24h');
  assert.equal(cancelMobilePickerDraft(draft).committedValue, '1h');
  assert.equal(confirmMobilePickerDraft(draft).committedValue, '24h');

  assert.equal(stepNumberInputValue('', 1, { min: 3, max: 90 }), '3');
  assert.equal(stepNumberInputValue('abc', -1, { max: 10 }), '0');
  assert.equal(stepNumberInputValue('90', 1, { min: 3, max: 90 }), '90');
  assert.equal(stepNumberInputValue('3', -1, { min: 3, max: 90 }), '3');
  assert.equal(stepNumberInputValue('120', -1, { min: 3, max: 90 }), '90');
  assert.equal(stepNumberInputValue('0.1', 1, { step: 0.2 }), '0.3');
  assert.equal(stepNumberInputValue('1.25', 1, { step: 1 }), '2.25');
  assert.equal(stepNumberInputValue(`1.${'0'.repeat(120)}`, 1, { step: 1 }), '2');
  assert.equal(stepNumberInputValue('1e-3', 1, { step: 0.1 }), '0.101');
  assert.equal(stepNumberInputValue('0', 1, { step: 1e-7 }), '1e-7');

  const numberInputRef = React.createRef<HTMLInputElement>();
  const numberWithUnitHtml = renderToStaticMarkup(
    React.createElement(HyperGlassNumberInput, { ref: numberInputRef, value: '30', onChange: () => {}, min: 10, max: 60, unit: '秒', stepperLabel: '时长' }),
  );
  assert.ok(numberWithUnitHtml.includes('aria-label="减少 时长"') && numberWithUnitHtml.includes('aria-label="增加 时长"'));
  assert.ok(!numberWithUnitHtml.includes('stepperLabel'));
  assert.ok(numberWithUnitHtml.includes('hg-number-field') && numberWithUnitHtml.includes('type="number"'));
  assert.ok(numberWithUnitHtml.includes('hg-number-unit') && numberWithUnitHtml.includes('>秒<'));
  assert.equal((numberWithUnitHtml.match(/class="hg-number-step"/g) ?? []).length, 2);

  const numberNoStepperHtml = renderToStaticMarkup(
    React.createElement(HyperGlassNumberInput, { ref: () => {}, value: '443', onChange: () => {}, stepper: false }),
  );
  assert.ok(!numberNoStepperHtml.includes('hg-number-stepper'));

  const textareaRef = React.createRef<HTMLTextAreaElement>();
  const textareaEl = HyperGlassTextarea({ ref: textareaRef, variant: 'code', value: 'pem', onChange: () => {} });
  assert.equal((textareaEl.props as { ref?: React.Ref<HTMLTextAreaElement> }).ref, textareaRef);
  const codeTextareaHtml = renderToStaticMarkup(
    React.createElement(HyperGlassTextarea, { ref: textareaRef, variant: 'code', value: 'pem', onChange: () => {} }),
  );
  assert.ok(codeTextareaHtml.includes('<textarea') && codeTextareaHtml.includes('hg-textarea is-code'));

  const iconOnlyCheckboxHtml = renderToStaticMarkup(
    React.createElement(HyperGlassCheckbox, { checked: true, ariaLabel: '选择', onChange: () => {} }),
  );
  assert.ok(iconOnlyCheckboxHtml.includes('type="checkbox"') && iconOnlyCheckboxHtml.includes('aria-label="选择"'));
  assert.ok(iconOnlyCheckboxHtml.includes('hg-check-box') && !iconOnlyCheckboxHtml.includes('hg-check-copy'));

  const radioHtml = renderToStaticMarkup(
    React.createElement(HyperGlassRadio, { name: 'mode', value: 'keep', checked: true, label: '保留配置', onChange: () => {} }),
  );
  assert.ok(radioHtml.includes('type="radio"') && radioHtml.includes('hg-radio-box') && radioHtml.includes('hg-radio-dot'));
  assert.ok(radioHtml.includes('hg-check-copy') && radioHtml.includes('保留配置'));

  assert.equal(resolveTaskProgressPresentation(95, false, 'transferring').tone, 'primary');
  const unconfirmed = resolveTaskProgressPresentation(100, false, 'completed');
  assert.equal(unconfirmed.tone, 'primary');
  assert.equal(unconfirmed.statusText, '已传输 100% · 正在确认');
  assert.equal(unconfirmed.isIndeterminateConfirm, true);
  assert.equal(resolveTaskProgressPresentation(100, true, 'completed').tone, 'success');
});

function assertNoDemoComparisonCopy(html: string, label: string) {
  for (const term of ['真实设备模式', '演示', '伪造', '演练']) {
    assert.ok(!html.includes(term), `${label} live HTML leaked demo-comparison term: ${term}`);
  }
}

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

test('Docker workbench protected aliases, Compose trust normalization, non-finite clamp, and SSR', () => {
  assert.equal(isProtectedDockerContainer('miot_central'), true);
  assert.equal(isProtectedDockerContainer('sidecar, MIOT_CENTRAL '), true);
  assert.equal(isProtectedDockerContainer('helper, jellyfin'), false);
  assert.equal(DOCKER_RESTART_POLICY_OPTIONS.length, 4);

  const images = [
    { id: '1', repository: 'jellyfin/jellyfin', tag: 'latest', sizeText: '1.1 GB', pulledAtMs: 200, createdAtMs: 150, pulledAtLabel: '', createdAtLabel: '', inUse: true },
    { id: '2', repository: 'linuxserver/qbittorrent', tag: 'latest', sizeText: '420 MB', pulledAtMs: 500, createdAtMs: 100, pulledAtLabel: '', createdAtLabel: '', inUse: true },
  ];
  assert.equal(sortDockerImages(images, 'pulled_desc')[0].id, '2');
  assert.equal(sortDockerImages(images, 'pulled_asc')[0].id, '1');
  assert.equal(sortDockerImages(images, 'created_desc')[0].id, '1');

  assert.equal(DEFAULT_DOCKER_LOG_TAIL, '200');
  assert.deepEqual(DOCKER_LOG_TAIL_OPTIONS.map((opt) => opt.id), ['100', '200', '500']);
  assert.equal(DOCKER_LOG_MAX_LINES, 2000);

  // Docker container log API path, filtering, incremental append deduplication, capping, and filename formatting
  assert.equal(
    buildDockerLogsApiPath('c-1', { tail: '200' }),
    '/api/containers/logs?id=c-1&tail=200',
  );
  assert.equal(
    buildDockerLogsApiPath('c-1', { tail: '500', timestamps: true, since: '2026-12-30T10:00:00Z' }),
    '/api/containers/logs?id=c-1&tail=500&timestamps=1&since=2026-12-30T10%3A00%3A00Z',
  );

  const sampleLogLines = [
    '2026-12-30T10:00:00Z INFO Server started on port 8096',
    '2026-12-30T10:00:01Z WARN Cache miss for user-1',
    '2026-12-30T10:00:02Z ERROR Failed to connect to upstream',
  ];
  const emptyFilter = filterDockerLogLines(sampleLogLines, '   ');
  assert.equal(emptyFilter.hasQuery, false);
  assert.equal(emptyFilter.matchCount, 3);
  assert.equal(emptyFilter.totalCount, 3);

  const matchedFilter = filterDockerLogLines(sampleLogLines, 'error');
  assert.equal(matchedFilter.hasQuery, true);
  assert.equal(matchedFilter.matchCount, 1);
  assert.equal(matchedFilter.totalCount, 3);
  assert.deepEqual(matchedFilter.lines, ['2026-12-30T10:00:02Z ERROR Failed to connect to upstream']);

  const zeroFilter = filterDockerLogLines(sampleLogLines, 'nonexistent-token');
  assert.equal(zeroFilter.hasQuery, true);
  assert.equal(zeroFilter.matchCount, 0);
  assert.deepEqual(zeroFilter.lines, []);

  // Deduplicate overlapping boundary lines returned by Docker --since (1s granularity)
  const deduped = appendDockerLogLines(
    ['line-1', 'line-2', 'line-3'],
    'line-2\nline-3\nline-4\nline-5',
  );
  assert.deepEqual(deduped, ['line-1', 'line-2', 'line-3', 'line-4', 'line-5']);

  // Exact duplicate tail poll produces no duplicate lines
  const noNewLines = appendDockerLogLines(['line-1', 'line-2'], 'line-1\nline-2');
  assert.deepEqual(noNewLines, ['line-1', 'line-2']);

  // Synthetic regression 1: identical log body at different timestamps must both be preserved
  // even when visual timestamps are hidden (default), while boundary occurrence counts deduplicate repeats.
  const sameBodyDifferentTs = appendDockerLogLinesDetailed(
    ['2026-12-30T10:00:00.100000000Z heartbeat'],
    '2026-12-30T10:00:02.200000000Z heartbeat',
    { tailLimit: 200 },
  );
  assert.deepEqual(sameBodyDifferentTs.lines, [
    '2026-12-30T10:00:00.100000000Z heartbeat',
    '2026-12-30T10:00:02.200000000Z heartbeat',
  ]);
  assert.equal(sameBodyDifferentTs.appendedCount, 1);
  assert.equal(sameBodyDifferentTs.mayHaveMissedLines, false);
  assert.deepEqual(formatDockerLogLines(sameBodyDifferentTs.lines, false), ['heartbeat', 'heartbeat']);
  assert.deepEqual(formatDockerLogLines(sameBodyDifferentTs.lines, true), [
    '2026-12-30T10:00:00.100000000Z heartbeat',
    '2026-12-30T10:00:02.200000000Z heartbeat',
  ]);

  // Same boundary timestamp occurrence count: 2 existing vs 2 incoming -> 0 new; 2 existing vs 3 incoming -> 1 new
  const boundaryExactRepeat = appendDockerLogLinesDetailed(
    ['2026-12-30T10:00:01Z heartbeat', '2026-12-30T10:00:01Z heartbeat'],
    '2026-12-30T10:00:01Z heartbeat\n2026-12-30T10:00:01Z heartbeat',
    { tailLimit: 200 },
  );
  assert.equal(boundaryExactRepeat.lines.length, 2);
  assert.equal(boundaryExactRepeat.appendedCount, 0);

  const boundaryExtraRepeat = appendDockerLogLinesDetailed(
    ['2026-12-30T10:00:01Z heartbeat', '2026-12-30T10:00:01Z heartbeat'],
    '2026-12-30T10:00:01Z heartbeat\n2026-12-30T10:00:01Z heartbeat\n2026-12-30T10:00:01Z heartbeat',
    { tailLimit: 200 },
  );
  assert.equal(boundaryExtraRepeat.lines.length, 3);
  assert.equal(boundaryExtraRepeat.appendedCount, 1);
  assert.deepEqual(formatDockerLogLines(boundaryExtraRepeat.lines, false), [
    'heartbeat',
    'heartbeat',
    'heartbeat',
  ]);

  // Synthetic regression 2: normal timestamped overlap deduplicates cleanly; hitting tail window flags potential gap
  const normalTsOverlap = appendDockerLogLinesDetailed(
    [
      '2026-12-30T10:00:00.100Z line-1',
      '2026-12-30T10:00:01.200Z line-2',
      '2026-12-30T10:00:01.500Z line-3',
    ],
    [
      '2026-12-30T10:00:01.200Z line-2',
      '2026-12-30T10:00:01.500Z line-3',
      '2026-12-30T10:00:02.100Z line-4',
    ].join('\n'),
    { tailLimit: 100 },
  );
  assert.deepEqual(formatDockerLogLines(normalTsOverlap.lines, false), [
    'line-1',
    'line-2',
    'line-3',
    'line-4',
  ]);
  assert.equal(normalTsOverlap.mayHaveMissedLines, false);

  const overflowBatch = Array.from(
    { length: 100 },
    (_, idx) => `2026-12-30T10:00:05.${String(idx).padStart(3, '0')}Z burst-${idx + 1}`,
  ).join('\n');
  const tailOverflow = appendDockerLogLinesDetailed(
    ['2026-12-30T10:00:00.000Z initial-line'],
    overflowBatch,
    { tailLimit: 100 },
  );
  assert.equal(tailOverflow.mayHaveMissedLines, true);
  assert.equal(tailOverflow.lines.length, 101);

  const continuousBatch = [
    '2026-12-30T10:00:00.000Z line-0',
    '2026-12-30T10:00:01.000Z line-1',
    ...Array.from(
      { length: 98 },
      (_, idx) => `2026-12-30T10:00:02.${String(idx).padStart(3, '0')}Z line-${idx + 2}`,
    ),
  ].join('\n');
  const continuousTail = appendDockerLogLinesDetailed(
    ['2026-12-30T10:00:00.000Z line-0', '2026-12-30T10:00:01.000Z line-1'],
    continuousBatch,
    { tailLimit: 100 },
  );
  assert.equal(continuousTail.mayHaveMissedLines, false);
  assert.equal(continuousTail.lines.length, 100);

  // Empty buffer after 0-line initial fetch (with since -> tailLimit set) hitting tail window must warn,
  // whereas normal first-screen / no-since fetch (tailLimit omitted) or sub-window incremental fetch must not warn.
  const emptyBufferIncrementalOverflow = applyDockerLogsPollSuccess(
    { lines: [], error: null, truncated: false, possibleGap: false },
    { logs: overflowBatch, truncated: false },
    { maxLines: DOCKER_LOG_MAX_LINES, tailLimit: 100 },
  );
  assert.equal(emptyBufferIncrementalOverflow.lines.length, 100);
  assert.equal(emptyBufferIncrementalOverflow.truncated, false);
  assert.equal(emptyBufferIncrementalOverflow.possibleGap, true);

  const emptyBufferNoSinceFullTail = applyDockerLogsPollSuccess(
    { lines: [], error: null, truncated: false, possibleGap: false },
    { logs: overflowBatch, truncated: false },
    { maxLines: DOCKER_LOG_MAX_LINES },
  );
  assert.equal(emptyBufferNoSinceFullTail.lines.length, 100);
  assert.equal(emptyBufferNoSinceFullTail.possibleGap, false);

  const partialBatch = Array.from(
    { length: 50 },
    (_, idx) => `2026-12-30T10:00:05.${String(idx).padStart(3, '0')}Z partial-${idx + 1}`,
  ).join('\n');
  const emptyBufferIncrementalUnderWindow = applyDockerLogsPollSuccess(
    { lines: [], error: null, truncated: false, possibleGap: false },
    { logs: partialBatch, truncated: false },
    { maxLines: DOCKER_LOG_MAX_LINES, tailLimit: 100 },
  );
  assert.equal(emptyBufferIncrementalUnderWindow.lines.length, 50);
  assert.equal(emptyBufferIncrementalUnderWindow.possibleGap, false);

  // Synthetic regression 3: recovery after initial fetch failure clears stale error and re-enables copy/export
  const failedInitialState = {
    lines: [] as string[],
    error: '读取容器实时日志超时，请稍后重试。',
    truncated: false,
    possibleGap: false,
  };
  assert.equal(
    canExportDockerLogs({
      loading: false,
      error: failedInitialState.error,
      filteredLineCount: failedInitialState.lines.length,
    }),
    false,
  );
  const recoveredState = applyDockerLogsPollSuccess(
    failedInitialState,
    { logs: '2026-12-30T10:00:03Z recovered-heartbeat', truncated: false },
    { maxLines: DOCKER_LOG_MAX_LINES },
  );
  assert.equal(recoveredState.error, null);
  assert.deepEqual(formatDockerLogLines(recoveredState.lines, false), ['recovered-heartbeat']);
  assert.equal(
    canExportDockerLogs({
      loading: false,
      error: recoveredState.error,
      filteredLineCount: filterDockerLogLines(
        formatDockerLogLines(recoveredState.lines, false),
        '',
      ).lines.length,
    }),
    true,
  );
  const recoveredEmptyState = applyDockerLogsPollSuccess(
    failedInitialState,
    { logs: '', truncated: false },
    { maxLines: DOCKER_LOG_MAX_LINES },
  );
  assert.equal(recoveredEmptyState.error, null);
  assert.equal(
    canExportDockerLogs({
      loading: false,
      error: recoveredEmptyState.error,
      filteredLineCount: recoveredEmptyState.lines.length,
    }),
    false,
  );

  // Cap buffered log lines at DOCKER_LOG_MAX_LINES (2,000)
  const seedLines = Array.from({ length: 1998 }, (_, idx) => `seed-${idx + 1}`);
  const capped = appendDockerLogLines(seedLines, 'seed-1998\nnew-1\nnew-2\nnew-3\nnew-4');
  assert.equal(capped.length, 2000);
  assert.equal(capped[0], 'seed-3');
  assert.equal(capped[capped.length - 1], 'new-4');

  // Sanitized .log filename formatting
  const fixedDate = new Date('2026-12-30T08:05:09Z');
  assert.equal(
    formatDockerLogFilename('/jellyfin_hw:prod/1', fixedDate),
    'jellyfin_hw-prod-1-20261230-080509.log',
  );
  assert.equal(
    formatDockerLogFilename('   ///   ', fixedDate),
    'container-20261230-080509.log',
  );
  assert.equal(resolveDockerTabRefreshScope('images', false), 'overview');
  assert.equal(resolveDockerTabRefreshScope('volumes', false), 'overview');
  assert.equal(resolveDockerTabRefreshScope('images', true), 'images');
  assert.equal(resolveDockerTabRefreshScope('volumes', true), 'topology');
  assert.equal(resolveDockerTabRefreshScope('containers', true), 'overview');
  assert.equal(resolveDockerTabRefreshScope('compose', true), 'overview');
  assert.equal(normalizeDockerContainersList(null), null);
  assert.equal(normalizeDockerContainersList('bad'), null);
  const normContainers = normalizeDockerContainersList([
    { id: 'c1', name: 'web1', image: 'nginx:1.25', state: 'running', cpuPercent: Number.NaN },
  ]);
  assert.ok(normContainers !== null);
  assert.equal(normContainers[0].cpuPercent, 0);
  assert.equal(normalizeDockerImagesList(undefined), null);
  const normImages = normalizeDockerImagesList([
    { id: 'sha256:9', repository: 'nginx', tag: '1.25', pulledAtMs: Number.POSITIVE_INFINITY },
  ]);
  assert.ok(normImages !== null);
  assert.equal(normImages[0].pulledAtMs, 0);

  assert.equal(normalizeDockerOverviewPayload({ containers: [{ state: 'paused' }] })?.containers[0].state, 'paused');
  assert.equal(normalizeDockerOverviewPayload(null), null);
  const clamped = normalizeDockerOverviewPayload({
    containers: [{ id: 'c1', name: 'web1', image: 'nginx:1.25', state: 'restarting', cpuPercent: Number.NaN }],
    images: [{ id: 'sha256:1', repository: 'nginx', tag: '1.25', pulledAtMs: Number.POSITIVE_INFINITY, createdAtMs: Number.NaN }],
    composeStacks: [{ name: 'media-stack', updatedAt: Number.NaN, pendingUpdate: true }],
    unconfirmedComposeDeployments: [{ name: 'fresh-stack', kind: 'create', updatedAt: Number.POSITIVE_INFINITY }],
  });
  assert.ok(clamped !== null);
  assert.equal(clamped.containers[0].state, 'restarting');
  assert.equal(clamped.containers[0].cpuPercent, 0);
  assert.equal(clamped.images[0].pulledAtMs, 0);
  assert.equal(clamped.composeStacks[0].updatedAt, 0);

  const untrusted = normalizeDockerComposeEnginePayload({
    available: false, source: 'missing', version: '', managedInstalled: true, managedTrusted: false,
    managedDigestTrustSource: 'host_privileged_recorded_sha256', managedRequiresHostPrivilege: true,
    managedUntrustedReason: '受管 Compose 二进制 SHA-256 未匹配官方可信摘要', canUninstallManaged: true, binaryPath: '', managedBinaryPath: '/data/plugin/dockerctl/bin/docker-compose',
  });
  assert.equal(untrusted?.managedTrusted, false);
  assert.equal(untrusted?.canUninstallManaged, true);
  assert.equal(untrusted?.managedDigestTrustSource, 'host_privileged_recorded_sha256');
  assert.equal(untrusted?.managedRequiresHostPrivilege, true);

  const hpDisabled = normalizeDockerHostPrivilegePayload({ state: 'DISABLED', enabled: false });
  const hpPending = normalizeDockerHostPrivilegePayload({
    state: 'PENDING',
    enabled: false,
    pendingCode: 'ABCD1234',
    pendingRemainingSec: 590,
    sshApproveCommand: 'python3 /data/plugin/dockerctl/current/server.py host-privilege approve --code ABCD1234',
  });
  const hpEnabled = normalizeDockerHostPrivilegePayload({
    state: 'ENABLED',
    enabled: true,
    enabledVia: 'ssh_approve',
    expiresAtMs: null,
    sshRequestCommand: 'python3 /data/plugin/dockerctl/current/server.py host-privilege request',
    sshRevokeCommand: 'python3 /data/plugin/dockerctl/current/server.py host-privilege revoke',
  });
  const hpLegacyVia = normalizeDockerHostPrivilegePayload({
    state: 'ENABLED',
    enabled: true,
    enabledVia: 'ssh_enable',
  });
  assert.equal(hpDisabled?.state, 'DISABLED');
  assert.equal(hpPending?.pendingCode, 'ABCD1234');
  assert.equal(hpEnabled?.enabled, true);
  assert.equal(hpEnabled?.enabledVia, 'ssh_approve');
  assert.equal(hpEnabled?.sshRequestCommand, 'python3 /data/plugin/dockerctl/current/server.py host-privilege request');
  assert.equal(hpLegacyVia?.enabledVia, null);

  assert.equal(HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC, 3);
  assert.equal(HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC, 1);
  assert.ok(HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS >= 15_000);
  assert.ok(HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS >= 1_000);

  // Relative pending countdown ignores skewed server absolute timestamps.
  const baseReceivedMs = 1_700_000_000_000;
  const skewedBehindDeadline = computeHostPrivilegePendingDeadlineMs(
    { state: 'PENDING', pendingRemainingSec: 590.9 },
    baseReceivedMs,
  );
  assert.equal(skewedBehindDeadline, baseReceivedMs + 590_000);
  assert.equal(computeHostPrivilegePendingRemainingSec(baseReceivedMs, skewedBehindDeadline), 590);
  assert.equal(computeHostPrivilegePendingRemainingSec(baseReceivedMs + 1_000, skewedBehindDeadline), 589);
  assert.equal(computeHostPrivilegePendingRemainingSec(baseReceivedMs + 589_001, skewedBehindDeadline), 1);
  assert.equal(computeHostPrivilegePendingRemainingSec(baseReceivedMs + 590_000, skewedBehindDeadline), 0);
  assert.equal(computeHostPrivilegePendingRemainingSec(baseReceivedMs + 600_000, skewedBehindDeadline), 0);
  assert.equal(computeHostPrivilegePendingRemainingSec(baseReceivedMs, null), 0);
  assert.equal(computeHostPrivilegePendingDeadlineMs({ state: 'DISABLED', pendingRemainingSec: 590 }, baseReceivedMs), null);
  assert.equal(computeHostPrivilegePendingDeadlineMs({ state: 'ENABLED', pendingRemainingSec: 590 }, baseReceivedMs), null);
  assert.equal(computeHostPrivilegePendingDeadlineMs({ state: 'PENDING', pendingRemainingSec: 0 }, baseReceivedMs), null);
  assert.equal(computeHostPrivilegePendingDeadlineMs(null, baseReceivedMs), null);

  const reqChallenge = normalizeDockerHostPrivilegeChallenge(
    {
      kind: 'request',
      challengeId: '11111111-2222-4333-8444-555555555555',
      nonce: 'a'.repeat(64),
      issuedAtMs: 1_700_000_000_000,
      expiresAtMs: 1_700_000_300_000,
      ttlSec: 300,
      minDelaySec: 3,
    },
    'request',
  );
  assert.ok(reqChallenge !== null);
  assert.deepEqual(buildHostPrivilegeChallengeTriplet(reqChallenge), {
    challengeId: '11111111-2222-4333-8444-555555555555',
    nonce: 'a'.repeat(64),
    issuedAtMs: 1_700_000_000_000,
  });
  assert.equal(
    normalizeDockerHostPrivilegeChallenge({ ...reqChallenge, kind: 'revoke' }, 'request'),
    null,
  );
  assert.equal(
    normalizeDockerHostPrivilegeChallenge({ ...reqChallenge, nonce: '' }, 'request'),
    null,
  );
  assert.equal(
    normalizeDockerHostPrivilegeChallenge({ ...reqChallenge, ttlSec: 0 }, 'request'),
    null,
  );

  assert.equal(isHostPrivilegeChallengeInvalidatedError('HOST_PRIVILEGE_CHALLENGE_INVALID'), true);
  assert.equal(isHostPrivilegeChallengeInvalidatedError('HOST_PRIVILEGE_CHALLENGE_EXPIRED'), true);
  for (const code of ['ALREADY_PENDING', 'ALREADY_ENABLED', 'NOT_ENABLED']) {
    assert.equal(isHostPrivilegeChallengeInvalidatedError('HOST_PRIVILEGE_' + code), true);
  }
  assert.equal(isHostPrivilegeChallengeInvalidatedError('HOST_PRIVILEGE_CONFIRMATION_REQUIRED'), false);
  assert.equal(isHostPrivilegeChallengeInvalidatedError('HOST_PRIVILEGE_COUNTDOWN_NOT_ELAPSED'), false);
  assert.equal(computeChallengeRemainingSec(10_000, 12_100), 3);
  assert.equal(computeChallengeRemainingSec(13_000, 12_100), 0);

  const baseReqGate = {
    hasChallenge: true,
    invalidated: false,
    expired: false,
    countdownRemainingSec: 0,
    checkboxChecked: true,
    confirmAcked: true,
    confirmSending: false,
    submitting: false,
  };
  assert.equal(canSubmitHostPrivilegeRequest(baseReqGate), true);
  assert.equal(canSubmitHostPrivilegeRequest({ ...baseReqGate, countdownRemainingSec: 1 }), false);
  assert.equal(canSubmitHostPrivilegeRequest({ ...baseReqGate, checkboxChecked: false }), false);
  assert.equal(canSubmitHostPrivilegeRequest({ ...baseReqGate, confirmAcked: false }), false);
  assert.equal(canSubmitHostPrivilegeRequest({ ...baseReqGate, invalidated: true }), false);
  assert.equal(canSubmitHostPrivilegeRequest({ ...baseReqGate, expired: true }), false);

  assert.equal(
    canSubmitHostPrivilegeRevoke({
      hasChallenge: true,
      invalidated: false,
      expired: false,
      countdownRemainingSec: 0,
      submitting: false,
    }),
    true,
  );
  assert.equal(
    canSubmitHostPrivilegeRevoke({
      hasChallenge: true,
      invalidated: false,
      expired: false,
      countdownRemainingSec: 1,
      submitting: false,
    }),
    false,
  );
  assert.equal(
    canSubmitHostPrivilegeRevoke({
      hasChallenge: true,
      invalidated: true,
      expired: false,
      countdownRemainingSec: 0,
      submitting: false,
    }),
    false,
  );

  const parsedConfirm = parseHostPrivilegeConfirmPayload(
    {
      errorCode: 'HOST_PRIVILEGE_CONFIRM_REQUIRED',
      actionKind: 'compose_engine_install',
      error: '需要确认自定义 Compose 二进制',
      actualSha256: 'a'.repeat(64),
      digestTrustSource: 'host_privileged_recorded_sha256',
      findings: [{ category: 'custom_compose_binary', title: '自定义二进制', summary: '仅防篡改', items: ['url'], highRisk: true }],
    },
    'compose_engine_install',
  );
  assert.equal(parsedConfirm?.actionKind, 'compose_engine_install');
  assert.equal(parsedConfirm?.actualSha256, 'a'.repeat(64));
  assert.equal(parsedConfirm?.findings.length, 1);

  const liveEmpty = renderToStaticMarkup(React.createElement(DockerWorkbench));
  assertNoDemoComparisonCopy(liveEmpty, 'DockerWorkbench');
  assert.ok(liveEmpty.includes('data-testid="docker-live-empty-state"'));
  assert.ok(!liveEmpty.includes('jellyfin-hw'));
  assert.ok(!liveEmpty.includes('data-testid="docker-host-privilege-banner"'));
  assert.equal(resolveDockerContainersEmptyState(true).state, 'verified_empty');
  assert.ok(renderToStaticMarkup(React.createElement(DockerWorkbench, { initialLiveSnapshot: { containers: [], hostPrivilege: hpDisabled } })).includes('0 / 0'));
  assert.ok(!renderToStaticMarkup(React.createElement(DockerWorkbench, { initialLiveSnapshot: { containers: [], hostPrivilege: hpDisabled } })).includes('data-testid="docker-host-privilege-banner"'));
  const pendingHtml = renderToStaticMarkup(React.createElement(DockerWorkbench, { initialLiveSnapshot: { containers: [], hostPrivilege: hpPending } }));
  assert.ok(pendingHtml.includes('data-testid="docker-host-privilege-banner"'));
  assert.ok(pendingHtml.includes('data-testid="docker-host-privilege-pending-countdown"'));
  assert.ok(pendingHtml.includes('剩余有效期 590 秒'));
  assert.ok(pendingHtml.includes('data-testid="docker-host-privilege-refresh-btn"'));
  assert.ok(pendingHtml.includes('class="hg-modal-warn-box"'));
  assert.ok(pendingHtml.includes('tabindex="-1"'));
  assert.ok(pendingHtml.includes('hg-host-priv-code-chip'));
  assert.ok(pendingHtml.includes('hg-host-priv-cmd-code'));
  assert.ok(pendingHtml.includes('ABCD1234'));
  const pendingExpiredHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      initialLiveSnapshot: {
        containers: [],
        hostPrivilege: { ...hpPending!, pendingRemainingSec: 0 },
      },
    }),
  );
  assert.ok(pendingExpiredHtml.includes('授权码可能已过期，请刷新状态或重新申请'));
  const pendingFractionHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      initialLiveSnapshot: {
        containers: [],
        hostPrivilege: { ...hpPending!, pendingRemainingSec: 590.9 },
      },
    }),
  );
  assert.ok(pendingFractionHtml.includes('剩余有效期 590 秒'));
  assert.ok(!pendingFractionHtml.includes('590.9'));
  const enabledHtml = renderToStaticMarkup(React.createElement(DockerWorkbench, { initialLiveSnapshot: { containers: [], hostPrivilege: hpEnabled } }));
  assert.ok(enabledHtml.includes('data-testid="docker-host-privilege-banner"'));
  assert.ok(enabledHtml.includes('class="hg-modal-danger-box"'));
  assert.ok(enabledHtml.includes('data-testid="docker-host-privilege-revoke-btn"'));
  assert.equal(
    computeScrollTargetTop({ elementTop: -320, containerTop: 0, currentScrollTop: 520, stickyHeaderHeight: 60, gapPx: 14 }),
    126,
  );
  assert.equal(
    computeScrollTargetTop({ elementTop: -260, containerTop: 44, currentScrollTop: 480, stickyHeaderHeight: 56, gapPx: 14 }),
    106,
  );
  assert.equal(
    computeScrollTargetTop({ elementTop: 50, containerTop: 0, currentScrollTop: 0, stickyHeaderHeight: 60, gapPx: 14 }),
    0,
  );
  assert.ok(renderToStaticMarkup(React.createElement(DockerWorkbench, { initialLiveSnapshot: clamped })).includes('data-testid="docker-unconfirmed-compose-banner"'));
  const dockerProtectedHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      initialLiveSnapshot: {
        containers: [
          {
            id: 'c-miot-central',
            name: 'miot_central',
            image: 'registry.mi.com/nas/miot-central:2.4.1',
            state: 'running',
            statusText: '运行中 · 已持续 18 天',
            ports: '127.0.0.1:8123->8123/tcp',
            cpuPercent: 1.8,
            memoryText: '148 MB',
            restartPolicy: 'always',
            protectedSystem: true,
          },
        ],
      },
    }),
  );
  assert.ok(dockerProtectedHtml.includes('data-testid="docker-container-row-miot_central"'));
  assert.match(
    dockerProtectedHtml,
    /<button[^>]*type="button"[^>]*data-testid="docker-miot-protected-badge"[^>]*>系统核心<\/button>/,
  );
  assert.ok(!dockerProtectedHtml.includes('title="小米 NAS 系统核心容器，禁止停止或删除"'));
  assert.ok(!dockerProtectedHtml.includes('系统核心容器 · 禁止停止或删除'));

  const topoOverview = normalizeDockerOverviewPayload({
    containers: [],
    volumes: [{ name: 'miot_data', driver: 'local', mountpoint: '/var/lib/docker/volumes/miot_data/_data', containers: ['miot_central'], protected: true, protectedReason: '原厂容器 miot_central 使用此卷' }],
    networks: [{ id: 'a'.repeat(64), name: 'media_net', driver: 'bridge', subnet: '172.28.0.0/16', gateway: '172.28.0.1', internal: true, containers: [], inUse: false, protected: false, protectedReason: '' }],
  });
  assert.equal(topoOverview?.volumes.length, 1);
  assert.equal(topoOverview?.volumes[0].inUse, true);
  assert.equal(topoOverview?.networks.length, 1);
  assert.equal(topoOverview?.networks[0].internal, true);
  assert.equal(normalizeDockerVolumesPayload(null).length, 0);
  assert.equal(normalizeDockerNetworksPayload([{ name: 'fallback_net' }])[0].name, 'fallback_net');
  assert.deepEqual(buildDockerNetworkRemovePayload({ id: 'A'.repeat(64), name: 'dup' }), { id: 'a'.repeat(64) });
  assert.deepEqual(buildDockerNetworkRemovePayload({ id: 'short', name: 'media_net' }), { name: 'media_net' });
  assert.equal(validateDockerVolumeCreateName('ok_vol-1.0'), null);
  assert.notEqual(validateDockerVolumeCreateName('-bad'), null);
  assert.equal(validateDockerNetworkCreateInput({ name: 'media_net', subnet: '172.28.0.0/16', gateway: '172.28.0.1' }), null);
  assert.notEqual(validateDockerNetworkCreateInput({ name: 'miot_internal', subnet: '', gateway: '' }), null);
  assert.notEqual(validateDockerNetworkCreateInput({ name: 'media_net', subnet: '', gateway: '172.28.0.1' }), null);
  assert.notEqual(validateDockerNetworkCreateInput({ name: 'media_net', subnet: '172.28.0.1/16', gateway: '' }), null);
  assert.notEqual(validateDockerNetworkCreateInput({ name: 'media_net', subnet: '172.28.0.0/24', gateway: '172.29.0.1' }), null);
});

test('Download task filter, fault-tolerant name parser, and SSR live isolation', () => {
  const tasks = [
    { id: 't1', name: 'Ubuntu', sizeText: '4G', downloadSpeedText: '2M/s', uploadSpeedText: '0', etaText: '2m', percent: 65, serverConfirmedCompleted: false, status: 'transferring' as const, category: 'downloading' as const, savePath: '/nas/pool0/u10001/data', peersText: '1/2' },
    { id: 't2', name: 'Debian', sizeText: '3G', downloadSpeedText: '0', uploadSpeedText: '0', etaText: '已完成', percent: 100, serverConfirmedCompleted: true, status: 'completed' as const, category: 'completed' as const, savePath: '/nas/pool0/u10001/data', peersText: '0' },
  ];
  assert.equal(filterDownloadTasks(tasks, 'all').length, 2);
  assert.equal(filterDownloadTasks(tasks, 'downloading').length, 1);
  assert.equal(filterDownloadTasks(tasks, 'completed').length, 1);
  assert.equal(inferDownloadTaskName('https://example.org/releases/Ubuntu%2024.04%20100%-ready%ZZ.iso?mirror=cn', 4), 'Ubuntu 24.04 100%-ready%ZZ.iso');
  assert.equal(safeDecodeUriComponent('100%-complete%20build%E0%A4%A.tar.gz'), '100%-complete build%E0%A4%A.tar.gz');

  const qbLiveHtml = renderToStaticMarkup(React.createElement(DownloadWorkbench, { providerId: 'qbittorrent' }));
  assertNoDemoComparisonCopy(qbLiveHtml, 'DownloadWorkbench');
  assert.ok(qbLiveHtml.includes('data-testid="download-live-empty-state"'));
  assert.ok(!qbLiveHtml.includes('80 MiB/s'));

  const downloadingModel = resolveDownloadTaskCardModel(
    {
      id: 'd1',
      name: 'Ubuntu-24.04.iso',
      sourceUri: 'https://example.org/Ubuntu-24.04.iso',
      sizeText: '5.68 GB',
      downloadedSizeText: '765.4 MB',
      downloadSpeedText: '12.4 MiB/s',
      uploadSpeedText: '1.1 MiB/s',
      etaText: '下载进行中 (32%) · 正在检索 DHT 与 Tracker 节点',
      percent: 32,
      serverConfirmedCompleted: false,
      status: 'transferring',
      category: 'downloading',
      savePath: '/nas/pool0/u10001/data/MediaLibrary',
      peersText: '正在检索 DHT 与 Tracker 节点',
    },
    'qbittorrent',
  );
  assert.equal(downloadingModel.statusLabel, '下载中');
  assert.equal(downloadingModel.percentText, '32%');
  assert.equal(downloadingModel.percentTone, 'primary');
  assert.equal(downloadingModel.sizeProgressText, '765.4 MB / 5.68 GB');
  assert.equal(downloadingModel.activityText, '正在检索 DHT 与 Tracker 节点');
  assert.equal(downloadingModel.canCopyLink, true);

  const seedingModel = resolveDownloadTaskCardModel(
    {
      id: 'd2',
      name: 'OpenWrt.tar.zst',
      sourceUri: 'magnet:?xt=urn:btih:1234',
      sizeText: '842 MiB',
      downloadSpeedText: '0 B/s',
      uploadSpeedText: '3.2 MiB/s',
      etaText: '做种中 (分享率 2.40)',
      percent: 100,
      serverConfirmedCompleted: true,
      status: 'completed',
      category: 'completed',
      engineStatus: 'uploading',
      savePath: '/nas/pool0/u10001/data/WorkArchive',
      peersText: '种子 19',
    },
    'qbittorrent',
  );
  assert.equal(seedingModel.statusLabel, '做种中');
  assert.equal(seedingModel.percentText, '100%');
  assert.equal(seedingModel.percentTone, 'success');
  assert.equal(seedingModel.sizeProgressText, '842 MiB / 842 MiB');

  const unresolvedModel = resolveDownloadTaskCardModel(
    {
      id: 'd3',
      name: 'Pending.bin',
      sizeText: '待解析',
      downloadSpeedText: '0 B/s',
      uploadSpeedText: '0 B/s',
      etaText: '已手动暂停',
      percent: 0,
      serverConfirmedCompleted: false,
      status: 'paused',
      category: 'stopped',
      savePath: '/nas/pool0/u10001/data',
      peersText: '',
    },
    'motrix',
  );
  assert.equal(unresolvedModel.statusLabel, '暂停中');
  assert.equal(unresolvedModel.sizeProgressText, '0 B / 待解析');
  assert.equal(unresolvedModel.activityText, '');
  assert.equal(unresolvedModel.sourceUri, null);
  assert.equal(unresolvedModel.canCopyLink, false);

  const zeroSpeedLegacy = resolveDownloadTaskCardModel(
    {
      id: 'd4',
      name: 'ZeroSpeed.iso',
      sourceUri: 'magnet:?xt=urn:btih:5678',
      sizeText: '1.2 GiB',
      downloadSpeedText: '0 B/s',
      uploadSpeedText: '0 B/s',
      etaText: '等待传输速率',
      percent: 12,
      serverConfirmedCompleted: false,
      status: 'transferring',
      category: 'downloading',
      savePath: '/nas/pool0/u10001/data',
      peersText: '正在检索 DHT 与 Tracker 节点',
    },
    'qbittorrent',
  );
  assert.equal(zeroSpeedLegacy.activityText, '正在检索 DHT 与 Tracker 节点');

  const emptyActivity = resolveDownloadTaskCardModel(
    {
      id: 'd5',
      name: 'ZeroSpeedOnly.iso',
      sizeText: '1.2 GiB',
      downloadSpeedText: '0 B/s',
      uploadSpeedText: '0 B/s',
      etaText: '等待传输速率',
      percent: 0,
      serverConfirmedCompleted: false,
      status: 'transferring',
      category: 'downloading',
      savePath: '/nas/pool0/u10001/data',
      peersText: '',
    },
    'qbittorrent',
  );
  assert.equal(emptyActivity.activityText, '');

  const confirmingModel = resolveDownloadTaskCardModel({
    ...tasks[0],
    status: 'confirming',
    percent: 100,
    serverConfirmedCompleted: false,
    etaText: '分片接收完成 · 等待落盘完整性校验（尚未找到可校验的文件）',
    peersText: '',
  }, 'motrix');
  assert.equal(confirmingModel.statusLabel, '校验中');
  assert.equal(confirmingModel.isIndeterminateConfirm, true);
  assert.equal(confirmingModel.activityText, '分片接收完成 · 等待落盘完整性校验（尚未找到可校验的文件）');

  const verifiedLegacy = resolveDownloadTaskCardModel(
    {
      id: 'd6',
      name: 'Done.iso',
      sizeText: '2.0 GiB',
      downloadSpeedText: '0 B/s',
      uploadSpeedText: '0 B/s',
      etaText: '已完成落盘完整性校验',
      percent: 100,
      serverConfirmedCompleted: true,
      status: 'completed',
      category: 'completed',
      savePath: '/nas/pool0/u10001/data',
      peersText: '已完成 · 落盘校验一致',
    },
    'motrix',
  );
  assert.equal(verifiedLegacy.activityText, '已完成落盘校验');
  assert.equal(verifiedLegacy.primaryToggleLabel, null);

  const errorModel = resolveDownloadTaskCardModel(
    {
      id: 'd7',
      name: 'Missing.iso',
      sourceUri: 'https://example.org/Missing.iso',
      sizeText: '1.0 GiB',
      downloadSpeedText: '0 B/s',
      uploadSpeedText: '0 B/s',
      etaText: '文件缺失',
      errorMessage: '文件缺失',
      percent: 42,
      serverConfirmedCompleted: false,
      status: 'error',
      category: 'stopped',
      savePath: '/nas/pool0/u10001/data',
      peersText: '',
    },
    'qbittorrent',
  );
  assert.equal(errorModel.statusLabel, '异常');
  assert.equal(errorModel.statusTone, 'danger');
  assert.equal(errorModel.percentTone, 'danger');
  assert.equal(errorModel.errorReason, '文件缺失');
  assert.equal(errorModel.activityText, '');
  assert.equal(errorModel.primaryToggleAction, 'resume');
  assert.equal(errorModel.primaryToggleLabel, '重试');
  assert.equal(unresolvedModel.primaryToggleAction, 'resume');
  assert.equal(unresolvedModel.primaryToggleLabel, '继续');
  assert.equal(downloadingModel.primaryToggleAction, 'pause');
  assert.equal(downloadingModel.primaryToggleLabel, '暂停');

  assert.equal(hasActiveDownloadTasks([{ status: 'transferring' }]), true);
  assert.equal(hasActiveDownloadTasks([{ status: 'confirming' }]), true);
  assert.equal(hasActiveDownloadTasks([{ status: 'queued' }]), true);
  assert.equal(hasActiveDownloadTasks([{ status: 'paused' }, { status: 'error' }, { status: 'completed' }]), false);
  assert.equal(hasActiveDownloadTasks([]), false);
});

test('download delete modal model and notice formatting', () => {
  for (const status of ['transferring', 'paused', 'queued', 'error'] as const) {
    const incompleteModel = resolveDownloadDeleteModalModel({
      name: 'ubuntu-24.04.iso',
      status,
      serverConfirmedCompleted: false,
    });
    assert.equal(incompleteModel.isCompleted, false);
    assert.equal(incompleteModel.title, '删除下载任务');
    assert.equal(incompleteModel.checkboxLabel, '同时删除未完成的临时文件');
    assert.equal(incompleteModel.defaultDeleteWithFiles, true);
    assert.equal(incompleteModel.confirmLabel, '确认删除');
  }

  for (const task of [
    { name: 'debian.iso', status: 'completed' as const, serverConfirmedCompleted: false },
    { name: 'debian.iso', status: 'paused' as const, serverConfirmedCompleted: true },
  ]) {
    const completedModel = resolveDownloadDeleteModalModel(task);
    assert.equal(completedModel.isCompleted, true);
    assert.equal(completedModel.title, '删除下载记录');
    assert.equal(completedModel.checkboxLabel, '同时删除已下载的文件');
    assert.equal(completedModel.defaultDeleteWithFiles, false);
    assert.equal(completedModel.confirmLabel, '确认删除');
  }

  assert.equal(
    formatDownloadDeleteNotice(
      { name: 'movie.mkv', status: 'transferring', serverConfirmedCompleted: false },
      { deleteWithFiles: true },
    ),
    '已移除「movie.mkv」并清理未完成的临时文件。',
  );
  assert.equal(
    formatDownloadDeleteNotice(
      { name: 'movie.mkv', status: 'transferring', serverConfirmedCompleted: false },
      { deleteWithFiles: true, unverifiedFilesKept: 2 },
    ),
    '已移除「movie.mkv」。有 2 个文件无法核实，已保留。',
  );
  assert.equal(
    formatDownloadDeleteNotice(
      { name: 'movie.mkv', status: 'paused', serverConfirmedCompleted: false },
      { deleteWithFiles: false },
    ),
    '已从下载队列移除「movie.mkv」（保留未完成的临时文件）。',
  );
  assert.equal(
    formatDownloadDeleteNotice(
      { name: 'album.zip', status: 'completed', serverConfirmedCompleted: true },
      { deleteWithFiles: true },
    ),
    '已移除「album.zip」并删除已下载文件。',
  );
  assert.equal(
    formatDownloadDeleteNotice(
      { name: 'album.zip', status: 'completed', serverConfirmedCompleted: true },
      { deleteWithFiles: false },
    ),
    '已从任务列表移除「album.zip」（保留已下载文件）。',
  );
  assert.equal(
    formatDownloadDeleteNotice(
      { name: 'partial.bin', status: 'transferring', serverConfirmedCompleted: false },
      { deleteWithFiles: true, deferredEngineCancel: true, fileCleanupSkipped: true },
    ),
    '已从任务列表移除「partial.bin」。本次未清理文件。',
  );
  assert.equal(
    formatDownloadDeleteNotice(
      { name: 'pending.torrent', status: 'queued', serverConfirmedCompleted: false },
      { deleteWithFiles: true, deferredEngineCancel: true },
    ),
    '已从任务列表移除「pending.torrent」。后台将尝试清理可确认属于该任务的临时文件。',
  );
  assert.equal(
    formatDownloadDeleteNotice(
      { name: 'offline.iso', status: 'completed', serverConfirmedCompleted: true },
      { deleteWithFiles: true, deferredFileCleanup: true },
    ),
    '已从任务列表移除「offline.iso」。后台将尝试清理可确认属于该任务的已下载文件。',
  );
});

test('download orphan task normalization, notices, and default-hidden banner', () => {
  assert.deepEqual(normalizeDownloadOrphanTasks(undefined), []);
  const parsed = normalizeDownloadOrphanTasks([
    {
      engineTaskId: 'orphan-1',
      name: 'ubuntu.iso',
      status: 'downloading',
      type: 'bt',
      totalBytes: 1024,
      downloadedBytes: 512,
      downloadSpeed: 64,
      infoHash: 'AABB',
    },
    { engineTaskId: '', name: 'ignored' },
    {
      engineTaskId: 'orphan-2',
      name: 'debian.iso',
      status: 'paused',
      type: 'direct',
    },
    {
      engineTaskId: 'orphan-3',
      name: 'fedora.iso',
      status: 'error',
      type: 'direct',
    },
  ]);
  assert.equal(parsed.length, 3);
  assert.equal(parsed[0].infoHash, 'aabb');
  assert.equal(
    formatDownloadOrphanSummary(parsed.slice(0, 2)),
    '「ubuntu.iso」、「debian.iso」',
  );
  assert.equal(
    formatDownloadOrphanSummary(parsed),
    '「ubuntu.iso」、「debian.iso」 等 3 项',
  );
  assert.equal(
    formatDownloadOrphanClearNotice({ clearedCount: 3, cleanedFilesCount: 5 }),
    '已从下载引擎清除 3 个残留任务，并清理 5 个未完成临时文件。',
  );
  assert.equal(
    formatDownloadOrphanClearNotice({ clearedCount: 1, cleanedFilesCount: 0 }),
    '已从下载引擎清除 1 个残留任务。',
  );
  assert.equal(
    formatDownloadOrphanClearNotice({
      clearedCount: 2,
      cleanedFilesCount: 0,
      tempCleanupSkipped: true,
    }),
    '已从下载引擎清除 2 个残留任务；因当前存储池未就绪或存在解析中的活动任务，已保留磁盘临时文件。',
  );
  assert.equal(
    formatDownloadOrphanClearNotice({ clearedCount: 0 }),
    '未在下载引擎中检测到残留任务。',
  );

  const motrixHtml = renderToStaticMarkup(
    React.createElement(DownloadWorkbench, { providerId: 'motrix' }),
  );
  assert.equal(motrixHtml.includes('download-orphan-banner'), false);
  assert.equal(motrixHtml.includes('download-clear-orphans-btn'), false);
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

  const uniqueLabels = buildPcBackupDeviceDisplayLabels([
    { deviceId: 'pc-a1b2c3d4e5f6', deviceName: 'Xiaomi-Book-Pro-16' },
    { deviceId: 'pc-998877665544', deviceName: 'Render-Workstation' },
  ]);
  assert.equal(uniqueLabels.get('pc-a1b2c3d4e5f6'), 'Xiaomi-Book-Pro-16');
  assert.equal(uniqueLabels.get('pc-998877665544'), 'Render-Workstation');

  const duplicateLabels = buildPcBackupDeviceDisplayLabels([
    { deviceId: 'pc-a1b2c3d4e5f6', deviceName: 'Xiaomi-Book-Pro-16' },
    { deviceId: 'pc-998877665544', deviceName: 'Xiaomi-Book-Pro-16' },
    { deviceId: 'pc-112233445566', deviceName: 'Render-Workstation' },
  ]);
  assert.equal(duplicateLabels.get('pc-a1b2c3d4e5f6'), 'Xiaomi-Book-Pro-16 (#e5f6)');
  assert.equal(duplicateLabels.get('pc-998877665544'), 'Xiaomi-Book-Pro-16 (#5544)');
  assert.equal(duplicateLabels.get('pc-112233445566'), 'Render-Workstation');

  const collidingSuffixLabels = buildPcBackupDeviceDisplayLabels([
    { deviceId: 'pc-office-01', deviceName: 'Work-PC' },
    { deviceId: 'pc-home-01', deviceName: 'Work-PC' },
  ]);
  assert.equal(collidingSuffixLabels.get('pc-office-01'), 'Work-PC (#ice-01)');
  assert.equal(collidingSuffixLabels.get('pc-home-01'), 'Work-PC (#ome-01)');
  assert.notEqual(
    collidingSuffixLabels.get('pc-office-01'),
    collidingSuffixLabels.get('pc-home-01'),
  );

  const trimmedDuplicateLabels = buildPcBackupDeviceDisplayLabels([
    { deviceId: 'pc-1', deviceName: 'Office-PC' },
    { deviceId: 'pc-2', deviceName: ' Office-PC ' },
  ]);
  assert.equal(trimmedDuplicateLabels.get('pc-1'), 'Office-PC (#1)');
  assert.equal(trimmedDuplicateLabels.get('pc-2'), 'Office-PC (#2)');

  const baseJob = {
    id: 'j1',
    pcName: 'Office-PC',
    sourcePath: 'D:\\Work',
    nasTargetPath: '/nas/pool0/u10001/data/Work',
    scheduleLabel: '每 6 小时增量同步',
    addedFiles: 1,
    modifiedFiles: 0,
    unchangedFiles: 2,
    transferredBytesText: '10 KB / 10 KB',
    percent: 100,
    serverConfirmedCompleted: false,
    status: 'confirming' as const,
    phase: 'confirming' as const,
    lastSyncAt: 'confirming',
  };
  assert.equal(resolvePcBackupJobPresentation(baseJob).progress.tone, 'primary');
  const partial = resolvePcBackupJobPresentation({ ...baseJob, phase: 'completed_with_warnings' });
  assert.equal(partial.badgeTone, 'warning');
  assert.equal(partial.progress.isIndeterminateConfirm, false);
  assert.equal(resolvePcBackupJobPresentation({ ...baseJob, serverConfirmedCompleted: true, phase: 'completed', status: 'completed' }).badgeTone, 'success');
  assert.equal(resolvePcBackupJobPresentation({ ...baseJob, localPaused: true }).badgeLabel, 'Windows 本机已暂停');
  assert.equal(resolvePcBackupJobPresentation({ ...baseJob, deviceRevoked: true }).badgeLabel, '设备已吊销');

  assert.equal(DEFAULT_PCBACKUP_RETENTION_POLICY.mode, 'off');
  assert.equal(PCBACKUP_RETENTION_MODE_OPTIONS.length, 3);
  assert.equal(PCBACKUP_RETENTION_MODE_OPTIONS[0].value, 'off');
  assert.equal(formatPcBackupRetentionLabel({ mode: 'off', maxVersions: 10, retentionDays: 30 }), '未开启历史版本');
  assert.equal(formatPcBackupRetentionLabel({ mode: 'count', maxVersions: 8, retentionDays: 30 }), '保留最近 8 个历史版本');
  assert.equal(formatPcBackupRetentionLabel({ mode: 'days', maxVersions: 10, retentionDays: 45 }), '保留 45 天内历史版本');
  assert.equal(formatPcBackupRetentionLabel(undefined), '未开启历史版本');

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

test('Routing, workbench client context, Shadow DOM isolation, QR matrix, and independent plugin closures', async () => {
  assert.equal(formatBackendUnavailableMessage('拉取镜像').includes('无法执行'), true);

  let stack = pushTransientModalLayer([], 'webdav-task-modal');
  stack = pushTransientModalLayer(stack, 'webdav-nested');
  assert.equal(isTopTransientModalLayer(stack, 'webdav-task-modal'), false);
  stack = removeTransientModalLayer(stack, 'webdav-nested');
  assert.equal(isTopTransientModalLayer(stack, 'webdav-task-modal'), true);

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

  // CSS / ShadowRoot isolation / Hub bundling / port matching
  const curDir = path.dirname(fileURLToPath(import.meta.url));
  const indexCss = fs.readFileSync(path.resolve(curDir, '../index.css'), 'utf8');
  const backdrop = indexCss.match(/\.hg-modal-backdrop\s*\{[^}]*\}/)?.[0] ?? '';
  assert.match(backdrop, /z-index:\s*190;/);
  const desktopShellRule =
    indexCss.match(/\.hg-app-shell\[data-host-channel="desktop_micro_app"\]\s*\{[^}]*\}/)?.[0] ?? '';
  assert.match(desktopShellRule, /contain:\s*layout paint;/);
  assert.match(desktopShellRule, /overflow:\s*hidden;/);
  const desktopScrollportRule =
    indexCss.match(/\.hg-desktop-scrollport\s*\{[^}]*\}/)?.[0] ?? '';
  assert.match(desktopScrollportRule, /overflow-y:\s*auto;/);
  const songloftCss = fs.readFileSync(
    path.resolve(curDir, '../workbenches/songloft/songloft.css'),
    'utf8',
  );
  assert.match(
    songloftCss,
    /\.hg-app-shell\[data-host-channel="desktop_micro_app"\]\s*>\s*\.hg-desktop-scrollport\s*\{[^}]*scrollbar-gutter:\s*stable;/,
  );
  const brandLogoRule = indexCss.match(/\.hg-brand-logo\s*\{[^}]*\}/)?.[0] ?? '';
  assert.match(brandLogoRule, /object-fit:\s*contain;/);
  const pickerBackdropRule = indexCss.match(/\.hg-picker-sheet-backdrop\s*\{[^}]*\}/)?.[0] ?? '';
  assert.match(pickerBackdropRule, /position:\s*fixed;/);
  assert.match(pickerBackdropRule, /inset:\s*0;/);
  assert.match(pickerBackdropRule, /backdrop-filter:/);
  assert.match(indexCss, /\.hg-picker-sheet-backdrop\.is-closing\s*\{/);
  assert.match(indexCss, /\.hg-wheel-column\s*\{[^}]*overflow-anchor:\s*none;/);
  assert.match(indexCss, /\.hg-wheel-column\s*\{[^}]*scroll-snap-type:\s*y mandatory;/);
  const pickerTitleRule = indexCss.match(/\.hg-picker-sheet-title\s*\{[^}]*\}/)?.[0] ?? '';
  assert.match(pickerTitleRule, /white-space:\s*nowrap;/);
  assert.ok(indexCss.includes('.hg-nvr-live-root'));
  assert.ok(indexCss.includes('.hg-nvr-playback-root'));
  assert.ok(indexCss.includes('.hg-nvr-cameras-root'));
  assert.ok(indexCss.includes('.hg-nvr-storage-layout'));
  assert.equal(indexCss.includes('.hg-checkbox-row'), false);
  const ultraNarrowBlock = indexCss.split('@media (max-width: 359px)')[1] ?? '';
  assert.match(ultraNarrowBlock, /\.hg-folder-action-bar \.hg-folder-btn-label,\s*\.hg-folder-create-btn \.hg-folder-btn-label\s*\{\s*display:\s*none;\s*\}/);
  const tabletMobileSection = indexCss.slice(0, indexCss.indexOf('@media (max-width: 359px)'));
  assert.ok(!tabletMobileSection.includes('.hg-folder-action-bar .hg-folder-btn-label'));
  const songloftSettingsSrc = fs.readFileSync(
    path.resolve(curDir, '../workbenches/songloft/Settings.tsx'),
    'utf8',
  );
  assert.ok(songloftSettingsSrc.includes('<FolderBrowserModal'));
  assert.ok(!songloftSettingsSrc.includes('function FolderPicker'));
  const timePickerCss = fs.readFileSync(path.resolve(curDir, '../components/TimePicker.css'), 'utf8');
  assert.ok(!timePickerCss.includes('.hg-time-layer[data-mobile="true"]'));
  assert.match(timePickerCss, /\.hg-time-dialog\s*\{/);
  assert.match(timePickerCss, /backdrop-filter:/);

  const nvrTimelineCss = fs.readFileSync(
    path.resolve(curDir, '../workbenches/nvr/nvrTimeline.css'),
    'utf8',
  );
  const nvrFullscreenBarRule =
    nvrTimelineCss.match(/\.nvr-player-bar\.is-fullscreen\s*\{[^}]*\}/)?.[0] ?? '';
  assert.ok(nvrFullscreenBarRule.length > 0);
  assert.equal(/backdrop-filter/i.test(nvrFullscreenBarRule), false);
  const nvrBackdropRule =
    nvrTimelineCss.match(/\.nvr-player-bar-backdrop\s*\{[^}]*\}/)?.[0] ?? '';
  assert.match(nvrBackdropRule, /--nvr-bar-scrim-fallback:\s*linear-gradient\(/);
  assert.match(nvrBackdropRule, /--nvr-bar-scrim-blur:\s*linear-gradient\(/);
  const nvrBlurLayersRule =
    nvrTimelineCss.match(/\.nvr-player-bar-blur-layers\s*\{[^}]*\}/)?.[0] ?? '';
  assert.match(nvrBlurLayersRule, /display:\s*none;/);
  assert.match(
    nvrTimelineCss,
    /@supports\s*\([\s\S]*backdrop-filter:\s*blur\(8px\)[\s\S]*mask-image:\s*linear-gradient\([\s\S]*\.nvr-player-shell:where\(:not\(\.is-nvr-touch\):not\(\[data-nvr-rotate\]\)\)\s+\.nvr-player-bar-blur-layers\s*\{\s*display:\s*block;\s*\}/,
  );
  assert.match(
    nvrTimelineCss,
    /\.nvr-player-shell:where\(:not\(\.is-nvr-touch\):not\(\[data-nvr-rotate\]\)\)\s+\.nvr-player-bar-scrim\s*\{\s*background:\s*var\(--nvr-bar-scrim-blur\);\s*\}/,
  );
  for (let layer = 1; layer <= 5; layer += 1) {
    const layerRule =
      nvrTimelineCss.match(
        new RegExp(`\\.nvr-player-bar-blur-layer:nth-child\\(${layer}\\)\\s*\\{[^}]*\\}`),
      )?.[0] ?? '';
    assert.match(layerRule, /backdrop-filter:\s*blur\(/);
    assert.match(layerRule, /mask-image:\s*linear-gradient\(/);
    assert.match(layerRule, /-webkit-mask-image:\s*linear-gradient\(/);
  }
  const coarseMediaBlock = nvrTimelineCss.split('@media (pointer: coarse)')[1] ?? '';
  assert.match(
    coarseMediaBlock,
    /\.nvr-player-shell\s+\.nvr-player-bar-blur-layers\s*\{\s*display:\s*none\s*!important;\s*\}/,
  );
  assert.match(
    coarseMediaBlock,
    /\.nvr-player-shell\s+\.nvr-player-bar-scrim\s*\{\s*background:\s*var\(--nvr-bar-scrim-fallback\);\s*\}/,
  );
  for (const selector of [
    ':root.no-backdrop-blur .nvr-player-shell .nvr-player-bar-blur-layers',
    ':root[data-glass-capability="fallback"] .nvr-player-shell .nvr-player-bar-blur-layers',
    ':host-context(.no-backdrop-blur) .nvr-player-shell .nvr-player-bar-blur-layers',
    ':host-context([data-glass-capability="fallback"]) .nvr-player-shell .nvr-player-bar-blur-layers',
    ':root.no-backdrop-blur .nvr-player-shell .nvr-player-bar-scrim',
    ':root[data-glass-capability="fallback"] .nvr-player-shell .nvr-player-bar-scrim',
    ':root.no-backdrop-blur .nvr-inline-play',
    ':root[data-glass-capability="fallback"] .nvr-fs-center-btn',
    ':host-context(.no-backdrop-blur) .nvr-speed-menu',
    ':host-context([data-glass-capability="fallback"]) .nvr-speed-menu',
  ]) {
    assert.ok(nvrTimelineCss.includes(selector), `nvrTimeline.css missing fallback selector ${selector}`);
  }
  const fallbackScrimBlock =
    nvrTimelineCss.split(':root.no-backdrop-blur .nvr-player-shell .nvr-player-bar-scrim')[1] ?? '';
  assert.match(
    fallbackScrimBlock,
    /background:\s*var\(--nvr-bar-scrim-fallback\);/,
  );
  const reducedTransparencyBlock =
    nvrTimelineCss.split('@media (prefers-reduced-transparency: reduce)')[1] ?? '';
  assert.match(
    reducedTransparencyBlock,
    /\.nvr-player-shell\s+\.nvr-player-bar-blur-layers\s*\{\s*display:\s*none\s*!important;\s*\}/,
  );
  assert.match(
    reducedTransparencyBlock,
    /\.nvr-player-shell\s+\.nvr-player-bar-scrim\s*\{\s*background:\s*var\(--nvr-bar-scrim-fallback\);\s*\}/,
  );
  assert.match(
    reducedTransparencyBlock,
    /\.nvr-inline-play,\s*\.nvr-fs-center-btn\s*\{[^}]*--nvr-center-btn-bg:\s*rgba\(11,\s*17,\s*28,\s*0\.84\);[^}]*--nvr-center-btn-bg-hover:\s*rgba\(15,\s*23,\s*38,\s*0\.92\);[^}]*backdrop-filter:\s*none\s*!important;/,
  );
  assert.equal(
    /\.nvr-inline-play,\s*\.nvr-fs-center-btn\s*\{[^}]*\bbackground:/.test(
      reducedTransparencyBlock,
    ),
    false,
  );
  assert.match(reducedTransparencyBlock, /\.nvr-speed-menu\s*\{[^}]*backdrop-filter:\s*none\s*!important;/);
  const nvrInlinePlayRule =
    nvrTimelineCss.match(/\.nvr-inline-play\s*\{[^}]*\}/)?.[0] ?? '';
  assert.match(nvrInlinePlayRule, /--nvr-center-btn-bg:\s*rgba\(11,\s*17,\s*28,\s*0\.84\);/);
  assert.match(nvrInlinePlayRule, /--nvr-center-btn-bg-hover:\s*rgba\(15,\s*23,\s*38,\s*0\.92\);/);
  assert.match(nvrInlinePlayRule, /background:\s*var\(--nvr-center-btn-bg\);/);
  const nvrFsCenterRule =
    nvrTimelineCss.match(/\.nvr-fs-center-btn\s*\{[^}]*\}/)?.[0] ?? '';
  assert.match(nvrFsCenterRule, /--nvr-center-btn-bg:\s*rgba\(11,\s*17,\s*28,\s*0\.84\);/);
  assert.match(nvrFsCenterRule, /--nvr-center-btn-bg-hover:\s*rgba\(15,\s*23,\s*38,\s*0\.92\);/);
  assert.match(nvrFsCenterRule, /background:\s*var\(--nvr-center-btn-bg\);/);
  assert.match(nvrTimelineCss, /\.nvr-fs-center-btn:hover\s*\{[^}]*background:\s*var\(--nvr-center-btn-bg-hover\);/);
  assert.match(
    nvrTimelineCss,
    /\.nvr-inline-play,\s*\.nvr-fs-center-btn\s*\{[^}]*--nvr-center-btn-bg:\s*rgba\(11,\s*17,\s*28,\s*0\.62\);[^}]*--nvr-center-btn-bg-hover:\s*rgba\(15,\s*23,\s*38,\s*0\.78\);[^}]*backdrop-filter:\s*blur\(12px\)/,
  );
  assert.match(
    fallbackScrimBlock,
    /\.nvr-inline-play,\s*[\s\S]*?--nvr-center-btn-bg:\s*rgba\(11,\s*17,\s*28,\s*0\.84\);[\s\S]*?--nvr-center-btn-bg-hover:\s*rgba\(15,\s*23,\s*38,\s*0\.92\);/,
  );
  assert.equal(nvrTimelineCss.includes('.nvr-stage-play-icon polygon'), false);
  assert.equal(nvrTimelineCss.includes('.nvr-fs-center-btn.is-paused'), false);
  const nvrBarShownRule =
    nvrTimelineCss.match(/\.nvr-player-bar\.is-fullscreen\.is-shown\s*\{[^}]*\}/)?.[0] ?? '';
  const nvrBarHiddenRule =
    nvrTimelineCss.match(/\.nvr-player-bar\.is-fullscreen\.is-hidden\s*\{[^}]*\}/)?.[0] ?? '';
  const backdropRootPropPattern =
    /\b(?:opacity|filter|clip-path|mask-image|-webkit-mask-image|isolation|mix-blend-mode)\b/i;
  for (const [label, rule] of [
    ['.nvr-player-bar.is-fullscreen', nvrFullscreenBarRule],
    ['.nvr-player-bar.is-fullscreen.is-shown', nvrBarShownRule],
    ['.nvr-player-bar.is-fullscreen.is-hidden', nvrBarHiddenRule],
    ['.nvr-player-bar-backdrop', nvrBackdropRule],
    ['.nvr-player-bar-blur-layers', nvrBlurLayersRule],
  ] as const) {
    assert.ok(rule.length > 0, `nvrTimeline.css missing rule ${label}`);
    assert.equal(
      backdropRootPropPattern.test(rule),
      false,
      `nvrTimeline.css ancestor rule ${label} must not set Backdrop Root properties: ${rule}`,
    );
  }
  assert.match(nvrBarShownRule, /visibility:\s*visible;/);
  assert.match(nvrBarShownRule, /pointer-events:\s*auto;/);
  assert.match(nvrBarHiddenRule, /pointer-events:\s*none;/);
  assert.match(nvrBarHiddenRule, /visibility:\s*hidden;/);
  assert.equal(nvrTimelineCss.includes('@property'), false);

  const parseCssRuleBlocks = (css: string): Array<{ selectors: string[]; body: string }> => {
    const blocks: Array<{ selectors: string[]; body: string }> = [];
    const rulePattern = /([^{};]+)\{([^{}]*)\}/g;
    for (const match of css.matchAll(rulePattern)) {
      const selectorText = (match[1] ?? '').trim();
      if (!selectorText || selectorText.startsWith('@')) continue;
      const selectors = selectorText
        .split(',')
        .map((part) => part.replace(/\s+/g, ' ').trim())
        .filter(Boolean);
      blocks.push({ selectors, body: match[2] ?? '' });
    }
    return blocks;
  };
  const allCssRules = parseCssRuleBlocks(nvrTimelineCss);
  const shownOpacityLeaves = [
    '.nvr-player-bar.is-fullscreen.is-shown > .nvr-player-track',
    '.nvr-player-bar.is-fullscreen.is-shown > .nvr-player-actions',
    '.nvr-player-bar.is-fullscreen.is-shown .nvr-player-bar-scrim',
  ];
  const shownOpacityRule = allCssRules.find((rule) =>
    shownOpacityLeaves.every((sel) => rule.selectors.includes(sel)),
  );
  assert.ok(shownOpacityRule, 'nvrTimeline.css missing shown leaf opacity rule');
  assert.match(shownOpacityRule.body, /\bopacity:\s*1;/);
  assert.match(shownOpacityRule.body, /\btransition:\s*opacity\s+200ms\b/);
  assert.equal(
    shownOpacityRule.selectors.some((sel) => sel.includes('.nvr-player-bar-blur-layer')),
    false,
  );
  const shownDisabledTrackRule = allCssRules.find((rule) =>
    rule.selectors.includes(
      '.nvr-player-bar.is-fullscreen.is-shown > .nvr-player-track[aria-disabled="true"]',
    ),
  );
  assert.ok(shownDisabledTrackRule, 'nvrTimeline.css missing shown disabled track rule');
  assert.match(shownDisabledTrackRule.body, /\bopacity:\s*0\.45;/);
  assert.equal(/\btransition\s*:/i.test(shownDisabledTrackRule.body), false);

  const hiddenOpacityLeaves = [
    '.nvr-player-bar.is-fullscreen.is-hidden > .nvr-player-track',
    '.nvr-player-bar.is-fullscreen.is-hidden > .nvr-player-actions',
    '.nvr-player-bar.is-fullscreen.is-hidden .nvr-player-bar-scrim',
  ];
  const hiddenOpacityRule = allCssRules.find((rule) =>
    hiddenOpacityLeaves.every((sel) => rule.selectors.includes(sel)),
  );
  assert.ok(hiddenOpacityRule, 'nvrTimeline.css missing hidden leaf opacity rule');
  assert.match(hiddenOpacityRule.body, /\bopacity:\s*0;/);
  assert.match(hiddenOpacityRule.body, /\btransition:\s*opacity\s+180ms\s+ease-out;/);
  assert.equal(
    hiddenOpacityRule.selectors.some((sel) => sel.includes('.nvr-player-bar-blur-layer')),
    false,
  );

  const progressiveBlurSupportsMatch = nvrTimelineCss.match(
    /@supports\s*\(\s*\(\(backdrop-filter:\s*blur\(8px\)\)/,
  );
  const progressiveBlurSupportsStart = progressiveBlurSupportsMatch?.index ?? -1;
  assert.ok(progressiveBlurSupportsStart >= 0, 'missing progressive blur @supports block');
  const extractBalancedBlock = (source: string, openBraceIndex: number): string => {
    let depth = 0;
    for (let idx = openBraceIndex; idx < source.length; idx += 1) {
      if (source[idx] === '{') depth += 1;
      else if (source[idx] === '}') {
        depth -= 1;
        if (depth === 0) return source.slice(openBraceIndex + 1, idx);
      }
    }
    return '';
  };
  const progressiveBlurSupportsBlock = extractBalancedBlock(
    nvrTimelineCss,
    nvrTimelineCss.indexOf('{', progressiveBlurSupportsStart),
  );
  assert.ok(progressiveBlurSupportsBlock.includes('.nvr-player-bar-blur-layer:nth-child(1)'));
  const supportsRules = parseCssRuleBlocks(progressiveBlurSupportsBlock);
  const shownBlurTransitionRule = supportsRules.find((rule) =>
    rule.selectors.includes('.nvr-player-bar.is-fullscreen.is-shown .nvr-player-bar-blur-layer'),
  );
  assert.ok(shownBlurTransitionRule, 'missing shown blur-layer backdrop-filter transition rule');
  assert.match(shownBlurTransitionRule.body, /\btransition:[\s\S]*?(?<!-webkit-)backdrop-filter\s+200ms\b/);
  assert.match(shownBlurTransitionRule.body, /\btransition:[\s\S]*?-webkit-backdrop-filter\s+200ms\b/);
  assert.equal(/\bopacity\b/i.test(shownBlurTransitionRule.body), false);
  assert.equal(
    /(?:^|[;\s{])(?:-webkit-)?backdrop-filter\s*:/i.test(shownBlurTransitionRule.body),
    false,
  );
  const hiddenBlurTransitionRule = supportsRules.find((rule) =>
    rule.selectors.includes('.nvr-player-bar.is-fullscreen.is-hidden .nvr-player-bar-blur-layer'),
  );
  assert.ok(hiddenBlurTransitionRule, 'missing hidden blur-layer backdrop-filter transition rule');
  assert.match(hiddenBlurTransitionRule.body, /(?:^|[;\s{])backdrop-filter:\s*blur\(0px\);/);
  assert.match(hiddenBlurTransitionRule.body, /-webkit-backdrop-filter:\s*blur\(0px\);/);
  assert.match(hiddenBlurTransitionRule.body, /\btransition:[\s\S]*?(?<!-webkit-)backdrop-filter\s+180ms\s+ease-out\b/);
  assert.match(hiddenBlurTransitionRule.body, /\btransition:[\s\S]*?-webkit-backdrop-filter\s+180ms\s+ease-out\b/);
  assert.equal(/\bopacity\b/i.test(hiddenBlurTransitionRule.body), false);

  const reducedMotionBlock =
    nvrTimelineCss.split('@media (prefers-reduced-motion: reduce)')[1] ?? '';
  const reducedMotionTransitionRule = reducedMotionBlock.slice(
    0,
    reducedMotionBlock.indexOf('}') + 1,
  );
  assert.match(reducedMotionTransitionRule, /transition:\s*none;/);
  assert.match(reducedMotionTransitionRule, /\.nvr-player-bar\.is-fullscreen\b/);
  for (const selector of [
    '.nvr-player-bar.is-fullscreen.is-shown > .nvr-player-track',
    '.nvr-player-bar.is-fullscreen.is-shown > .nvr-player-actions',
    '.nvr-player-bar.is-fullscreen.is-shown .nvr-player-bar-scrim',
    '.nvr-player-bar.is-fullscreen.is-shown .nvr-player-bar-blur-layer',
    '.nvr-player-bar.is-fullscreen.is-hidden > .nvr-player-track',
    '.nvr-player-bar.is-fullscreen.is-hidden > .nvr-player-actions',
    '.nvr-player-bar.is-fullscreen.is-hidden .nvr-player-bar-scrim',
    '.nvr-player-bar.is-fullscreen.is-hidden .nvr-player-bar-blur-layer',
  ]) {
    assert.ok(
      reducedMotionTransitionRule.includes(selector),
      `prefers-reduced-motion missing leaf selector ${selector}`,
    );
  }

  const nvrControlsSrc = fs.readFileSync(
    path.resolve(curDir, '../workbenches/nvr/NvrPlayerControls.tsx'),
    'utf8',
  );
  assert.ok(nvrControlsSrc.includes('className="nvr-player-bar-backdrop"'));
  assert.ok(nvrControlsSrc.includes('visible={shown}'));
  assert.ok(nvrControlsSrc.includes('if (active !== backdrop)'));
  assert.match(
    nvrControlsSrc,
    /onKeyDown=\{\(event\)\s*=>\s*\{\s*if\s*\(!visible\)\s*return;\s*event\.stopPropagation\(\);\s*\}\}/,
  );
  const backdropKeyDownBlock =
    nvrControlsSrc.match(/const handleBackdropKeyDown = [\s\S]*?revealAndResetTimer\(\);\s*\}\s*\};/)?.[0] ?? '';
  assert.match(backdropKeyDownBlock, /event\.defaultPrevented/);
  assert.match(backdropKeyDownBlock, /event\.altKey\s*\|\|\s*event\.ctrlKey\s*\|\|\s*event\.metaKey/);
  assert.match(backdropKeyDownBlock, /if\s*\(dur\s*<=\s*0\)\s*\{\s*return;\s*\}/);
  const nvrStageSrc = fs.readFileSync(
    path.resolve(curDir, '../workbenches/nvr/NvrFullscreenStage.tsx'),
    'utf8',
  );
  assert.ok(!nvrStageSrc.includes('FOCUSABLE_SELECTOR'));
  assert.ok(nvrStageSrc.includes('trapModalTabKey(stage, event)'));
  const modalStackSrc = fs.readFileSync(
    path.resolve(curDir, './modalStack.ts'),
    'utf8',
  );
  assert.ok(modalStackSrc.includes("!element.closest('[inert], [aria-hidden=\"true\"]')"));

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

  const dockerWorkbenchSrc = fs.readFileSync(
    path.resolve(curDir, '../workbenches/DockerWorkbench.tsx'),
    'utf8',
  );
  assert.ok(
    dockerWorkbenchSrc.includes("'/api/host-privilege'"),
    "DockerWorkbench missing endpoint '/api/host-privilege'",
  );
  for (const endpoint of [
    '/api/host-privilege/request/init',
    '/api/host-privilege/request/confirm',
    '/api/host-privilege/request/cancel',
    '/api/host-privilege/revoke/init',
    '/api/host-privilege/revoke/cancel',
    '/api/host-privilege/pending/cancel',
  ]) {
    assert.ok(dockerWorkbenchSrc.includes(endpoint), `DockerWorkbench missing endpoint ${endpoint}`);
  }
  assert.ok(
    dockerWorkbenchSrc.includes(
      '我已理解启用后会产生的权限变化，知晓该操作可能带来的风险，并自愿承担由此可能导致的不利后果',
    ),
  );
  assert.ok(!dockerWorkbenchSrc.includes('sshEnableCommand'));
  assert.ok(!dockerWorkbenchSrc.includes('复制 SSH enable 命令'));

  const appSrc = fs.readFileSync(path.resolve(curDir, '../App.tsx'), 'utf8');
  const mainSrc = fs.readFileSync(path.resolve(curDir, '../main.tsx'), 'utf8');
  for (const src of [mainSrc, appSrc]) {
    assert.ok(!src.includes('DeviceManagerApp') && !src.includes('/workbenches/'));
  }
  assert.ok(appSrc.includes('id="lanLogoutBtn"') && appSrc.includes("hubUrl('api/auth/logout')"));

  const adaptersRoot = path.resolve(curDir, '../../../adapters');
  for (const pluginId of STANDALONE_WORKBENCH_PLUGIN_IDS) {
    const spec = JSON.parse(fs.readFileSync(path.join(adaptersRoot, pluginId, 'spec.json'), 'utf8')) as { name: string; port: number };
    const entry = fs.readFileSync(path.resolve(curDir, `../entries/${pluginId}-main.tsx`), 'utf8');
    assert.match(entry, new RegExp(`\\bpluginId:\\s*['"]${pluginId}['"]`));
    assert.match(entry, new RegExp(`\\bport:\\s*${spec.port}\\b`));
    const iconFile = entry.match(/\biconFile:\s*['"]([^'"]+)['"]/)?.[1];
    const html = renderToStaticMarkup(React.createElement(WorkbenchShell, {
      meta: { pluginId, label: spec.name, icon: 'plugin-backup', port: spec.port, iconFile },
      onReturn: () => undefined,
      children: null,
    }));
    const expectedIcon = pluginId === 'motrix' ? 'icon.png' : 'icon.svg';
    assert.ok(html.includes('data-testid="workbench-return-market-btn"') && !html.includes('workbench-switcher'));
    assert.ok(
      html.includes(`<img class="hg-brand-logo" src="./${expectedIcon}"`) &&
        !html.includes('<span class="hg-brand-logo"'),
    );
  }
});

test('normalizeDownloadEngineStatusPayload parses idleIoHardening with legacy fallback', () => {
  const full = normalizeDownloadEngineStatusPayload(
    {
      providerId: 'qbittorrent',
      dockerReady: true,
      managedEngine: {
        exists: true,
        running: true,
        idleIoHardening: {
          profileVersion: 'v1',
          applied: true,
          needsRedeploy: false,
          configSynced: true,
          containerHardened: true,
          summary: '已启用闲置降唤醒',
        },
      },
    },
    'qbittorrent',
  );
  assert.ok(full !== null);
  assert.equal(full.managedEngine.idleIoHardening.applied, true);
  assert.equal(full.managedEngine.idleIoHardening.needsRedeploy, false);
  assert.equal(full.managedEngine.idleIoHardening.summary, '已启用闲置降唤醒');

  const legacy = normalizeDownloadEngineStatusPayload(
    {
      providerId: 'motrix',
      managedEngine: { exists: true, running: false },
    },
    'motrix',
  );
  assert.ok(legacy !== null);
  assert.equal(legacy.managedEngine.idleIoHardening.profileVersion, 'v1');
  assert.equal(legacy.managedEngine.idleIoHardening.applied, false);
  assert.equal(legacy.managedEngine.idleIoHardening.needsRedeploy, false);
});

test('Docker container upgrade eligibility, pending recovery overview normalization, and SSR', () => {
  const overview = normalizeDockerOverviewPayload({
    containers: [
      { id: 'c1', name: 'miot_central', image: 'mi:1', state: 'running', restartPolicy: 'always', protectedSystem: true },
      { id: 'c2', name: 'xiaomi-hub-qbittorrent', image: 'qb:5', state: 'running', restartPolicy: 'unless-stopped', managedByHub: true },
      { id: 'c3', name: 'immich-web', image: 'immich:1', state: 'running', restartPolicy: 'unless-stopped', composeProject: 'media' },
      { id: 'c4', name: 'portainer', image: 'portainer/portainer-ce:lts', state: 'running', restartPolicy: 'always' },
    ],
    pendingContainerUpgrades: [
      {
        transactionId: 'dk-upg-aabbcc112233',
        containerName: 'portainer',
        originalImage: 'portainer/portainer-ce:lts',
        targetImage: 'portainer/portainer-ce:2.21.5',
        backupContainerName: 'portainer-upgrade-bak-eeeeee',
        originalContainerId: 'e'.repeat(64),
        newContainerId: 'f'.repeat(64),
        wasRunning: true,
        stage: 'verifying',
        updatedAtMs: 1762600000000,
        backupExists: true,
        newContainerExists: true,
        newContainerState: 'paused',
        canRollback: true,
        canFinalize: true,
        lastError: '',
      },
      { transactionId: 'dk-upg-000000000002', containerName: 'unverified', inspectUnknown: true,
        canRollback: false, canFinalize: false },
    ],
  });
  assert.ok(overview !== null);
  assert.equal(overview.containers[0].upgradeSupported, false);
  assert.equal(overview.containers[1].managedByHub, true);
  assert.equal(overview.containers[1].upgradeSupported, false);
  assert.equal(overview.containers[2].composeProject, 'media');
  assert.equal(overview.containers[2].upgradeSupported, false);
  assert.equal(overview.containers[3].upgradeSupported, true);
  assert.equal(overview.pendingContainerUpgrades.length, 2);
  assert.equal(overview.pendingContainerUpgrades[0].inspectUnknown, false);
  assert.equal(overview.pendingContainerUpgrades[0].canRollback, true);

  assert.equal(
    resolveDockerContainerUpgradeEligibility({ name: 'portainer-upgrade-bak-123456' }).supported,
    false,
  );
  const confirm = parseContainerUpgradeConfirmPayload({
    errorCode: 'UPGRADE_HIGH_RISK_CONFIRM_REQUIRED',
    containerId: 'eeee',
    containerName: 'portainer',
    targetImage: 'portainer/portainer-ce:2.21.5',
    findings: [{ category: 'host_bind_mounts', title: '宿主机路径挂载', summary: 'socket', items: ['/var/run/docker.sock'], highRisk: true }],
  });
  assert.ok(confirm !== null);
  assert.equal(confirm.findings[0].items[0], '/var/run/docker.sock');

  const html = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      initialLiveSnapshot: {
        containers: overview.containers,
        pendingContainerUpgrades: overview.pendingContainerUpgrades,
      },
    }),
  );
  assert.ok(html.includes('data-testid="docker-pending-upgrades-banner"'));
  assert.ok(html.includes('暂时无法确认容器状态，请刷新后重试。'));
  assert.doesNotMatch(html, /缺失|不存在/);
  for (const action of ['rollback', 'finalize']) {
    assert.match(html, new RegExp('<button[^>]*disabled=""[^>]*data-testid="docker-recover-' +
      action + '-dk-upg-000000000002"'));
  }
  assert.ok(html.includes('仍保留已暂停的新容器，删除旧备份'));
  assert.ok(html.includes('data-testid="docker-recover-rollback-dk-upg-aabbcc112233"'));
  assert.ok(html.includes('data-testid="docker-recover-finalize-dk-upg-aabbcc112233"'));
  assert.ok(html.includes('data-testid="docker-upgrade-btn-portainer"'));
  assert.ok(html.includes('data-testid="docker-managed-badge-xiaomi-hub-qbittorrent"'));
  assert.ok(html.includes('data-testid="docker-compose-badge-immich-web"'));
  // Compose container should expose an enabled "管理栈" navigation button instead of a disabled upgrade button
  assert.match(
    html,
    /<button(?![^>]*\bdisabled\b)[^>]*data-testid="docker-upgrade-btn-immich-web"[^>]*>.*?<span>管理栈<\/span><\/button>/,
  );

  // Enriched composeStacks & GET /api/compose/stack detail normalizer
  const enrichedOverview = normalizeDockerOverviewPayload({
    containers: [],
    composeStacks: [
      {
        name: 'media-stack',
        updatedAt: 1762600000,
        status: 'partial',
        serviceCount: 2,
        runningCount: 1,
        totalCount: 2,
        hasEnv: true,
        envCount: 3,
        containers: [
          { id: 'c1', name: 'media-stack-web-1', image: 'nginx:alpine', state: 'running', statusText: 'Up 1h' },
          { id: 'c2', name: 'media-stack-db-1', image: 'postgres:16', state: 'exited', statusText: 'Exited' },
        ],
      },
    ],
  });
  assert.ok(enrichedOverview);
  assert.equal(enrichedOverview.composeStacks[0].status, 'partial');
  assert.equal(enrichedOverview.composeStacks[0].serviceCount, 2);
  assert.equal(enrichedOverview.composeStacks[0].runningCount, 1);
  assert.equal(enrichedOverview.composeStacks[0].totalCount, 2);
  assert.equal(enrichedOverview.composeStacks[0].hasEnv, true);
  assert.equal(enrichedOverview.composeStacks[0].envCount, 3);
  assert.equal(enrichedOverview.composeStacks[0].containers?.length, 2);

  const stackDetail = normalizeDockerComposeStackDetail({
    stack: { name: 'media-stack', updatedAt: 1762600000, status: 'running', serviceCount: 1, runningCount: 1, totalCount: 1, hasEnv: true, envCount: 2 },
    yaml: 'services:\n  app:\n    image: nginx:alpine\n',
    hasSourceYaml: true,
    env: [
      { key: 'APP_PORT', value: '8080', secret: false, masked: false },
      { key: 'DB_PASSWORD', value: '', secret: true, masked: true },
    ],
    pendingUpdate: false,
  });
  assert.ok(stackDetail);
  assert.equal(stackDetail.stack.name, 'media-stack');
  assert.equal(stackDetail.env.length, 2);
  assert.equal(stackDetail.env[1].secret, true);
  assert.equal(stackDetail.env[1].masked, true);

  const pullConfirm = parseHostPrivilegeConfirmPayload(
    {
      errorCode: 'HOST_PRIVILEGE_CONFIRM_REQUIRED',
      actionKind: 'compose_pull',
      warning: '宿主级权限二次确认',
      findings: [{ category: 'host_network', title: '宿主机网络', items: ['web: network_mode: host'] }],
    },
    'compose_pull',
  );
  assert.ok(pullConfirm);
  assert.equal(pullConfirm.actionKind, 'compose_pull');

  // Container remove eligibility & protected restart SSR button states
  assert.deepEqual(
    resolveDockerContainerRemoveEligibility({
      name: 'miot_central',
      state: 'exited',
      protectedSystem: true,
    }),
    { allowed: false, reason: '系统核心容器 miot_central 受保护，禁止删除' },
  );
  assert.equal(
    resolveDockerContainerRemoveEligibility({
      name: 'jellyfin-hw',
      state: 'running',
    }).allowed,
    false,
  );
  assert.equal(
    resolveDockerContainerRemoveEligibility({
      name: 'immich-web',
      state: 'restarting',
    }).allowed,
    false,
  );
  assert.deepEqual(
    resolveDockerContainerRemoveEligibility({
      name: 'watchtower-once',
      state: 'exited',
    }),
    { allowed: true, reason: '' },
  );
  assert.equal(
    resolveDockerContainerRemoveEligibility({
      name: 'xiaomi-hub-qbittorrent',
      state: 'exited',
      managedByHub: true,
    }).allowed,
    true,
  );

  const opsSsrHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      initialLiveSnapshot: {
        containers: [
          {
            id: 'c-miot-central',
            name: 'miot_central',
            image: 'registry.mi.com/nas/miot-central:2.4.1',
            state: 'running',
            statusText: '运行中',
            ports: 'host',
            cpuPercent: 1.5,
            memoryText: '128 MB',
            restartPolicy: 'always',
            protectedSystem: true,
          },
          {
            id: 'c-jellyfin',
            name: 'jellyfin-hw',
            image: 'jellyfin/jellyfin:10.9.11',
            state: 'running',
            statusText: '运行中',
            ports: '8096',
            cpuPercent: 8.0,
            memoryText: '512 MB',
            restartPolicy: 'unless-stopped',
          },
          {
            id: 'c-watchtower',
            name: 'watchtower-once',
            image: 'containrrr/watchtower:latest',
            state: 'exited',
            statusText: '已停止',
            ports: '无端口映射',
            cpuPercent: 0,
            memoryText: '0 MB',
            restartPolicy: 'no',
          },
        ],
      },
    }),
  );
  const buttonTagByTestId = (testId: string) => {
    const m = opsSsrHtml.match(new RegExp(`<button[^>]*data-testid="${testId}"[^>]*>`));
    assert.ok(m, `missing button ${testId}`);
    return m[0];
  };
  assert.ok(!/\bdisabled(?:=|\b)/.test(buttonTagByTestId('docker-protected-restart-btn-miot_central')));
  assert.ok(/\bdisabled(?:=|\b)/.test(buttonTagByTestId('docker-toggle-btn-miot_central')));
  assert.ok(/\bdisabled(?:=|\b)/.test(buttonTagByTestId('docker-remove-container-btn-miot_central')));
  assert.ok(/\bdisabled(?:=|\b)/.test(buttonTagByTestId('docker-remove-container-btn-jellyfin-hw')));
  assert.ok(!/\bdisabled(?:=|\b)/.test(buttonTagByTestId('docker-remove-container-btn-watchtower-once')));
});

test('Shared WheelPicker, MobilePickerSheet, and TimePicker state + SSR', () => {
  assert.equal(WHEEL_ROW_HEIGHT, 40);
  assert.equal(resolveWheelIndexFromScrollTop(-12, 10), 0);
  assert.equal(resolveWheelIndexFromScrollTop(0, 10), 0);
  assert.equal(resolveWheelIndexFromScrollTop(19, 10), 0);
  assert.equal(resolveWheelIndexFromScrollTop(21, 10), 1);
  assert.equal(resolveWheelIndexFromScrollTop(9999, 10), 9);
  assert.equal(resolveWheelIndexFromScrollTop(80, 0), 0);
  assert.equal(resolveWheelRowDistance(3, 3), 0);
  assert.equal(resolveWheelRowDistance(2, 3), 1);
  assert.equal(resolveWheelRowDistance(6, 3), 2);

  assert.deepEqual(splitTimeParts('08:05', false), ['08', '05']);
  assert.deepEqual(splitTimeParts('08:05:09', true), ['08', '05', '09']);
  assert.equal(isValidTimePart('24', 0, { allowEndOfDay: true }), true);
  assert.equal(isValidTimePart('24', 0, { allowEndOfDay: false }), false);
  assert.equal(isValidTimePart('00', 1, { allowEndOfDay: true, hourText: '24' }), true);
  assert.equal(isValidTimePart('15', 1, { allowEndOfDay: true, hourText: '24' }), false);
  assert.deepEqual(normalizeTimeParts(['24', '45'], { allowEndOfDay: true }), ['24', '00']);
  assert.equal(serializeTimeParts(['9', '5'], { showSeconds: false }), '09:05');
  assert.equal(serializeTimeParts(['24', '0'], { allowEndOfDay: true }), '24:00');
  assert.equal(serializeTimeParts(['24', '01'], { allowEndOfDay: true }), '');
  assert.deepEqual(resolveTimeWheelInitialParts(['99', ''], { allowEndOfDay: true }), ['00', '00']);
  assert.equal(formatTimeDisplay(['9', ''], false), '09:--');

  const wheelHtml = renderToStaticMarkup(
    React.createElement(WheelGroup, {
      unitLabels: ['小时', '分钟'],
      testId: 'test-wheel',
      children: React.createElement(WheelColumn, {
        options: [
          { value: '00', label: '00' },
          { value: '01', label: '01' },
        ],
        value: '01',
        onChange: () => {},
        ariaLabel: '小时',
        tabularNums: true,
        itemTestIdPrefix: 'hour-',
      }),
    }),
  );
  assert.ok(wheelHtml.includes('hg-wheel-viewport has-units'));
  assert.ok(wheelHtml.includes('hg-wheel-stage') && wheelHtml.includes('hg-wheel-lens'));
  assert.ok(wheelHtml.includes('hg-wheel-column hg-tabular-nums'));
  assert.ok(wheelHtml.includes('data-testid="hour-01"') && wheelHtml.includes('hg-wheel-row-label'));

  const closedSheetHtml = renderToStaticMarkup(
    React.createElement(MobilePickerSheet, {
      isOpen: false,
      title: '测试选择',
      portalOriginRef: { current: null },
      onCancel: () => {},
      onConfirm: () => {},
      children: null,
    }),
  );
  assert.equal(closedSheetHtml, '');

  const openSheetHtml = renderToStaticMarkup(
    React.createElement(MobilePickerSheet, {
      isOpen: true,
      title: '测试选择',
      portalOriginRef: { current: null },
      testId: 'demo-sheet',
      onCancel: () => {},
      onConfirm: () => {},
      children: React.createElement('div', null, 'body'),
    }),
  );
  assert.ok(openSheetHtml.includes('hg-picker-sheet-backdrop'));
  assert.ok(openSheetHtml.includes('hg-picker-sheet-topbar'));
  assert.ok(openSheetHtml.includes('>取消<') && openSheetHtml.includes('>确定<'));
  assert.ok(!openSheetHtml.includes('hg-btn'));

  const timePickerHtml = renderToStaticMarkup(
    React.createElement(TimePicker, {
      label: '结束时间',
      value: '24:00',
      allowEndOfDay: true,
      testId: 'rule-end',
      onChange: () => {},
    }),
  );
  assert.ok(timePickerHtml.includes('data-testid="rule-end"'));
  assert.ok(timePickerHtml.includes('value="24"') && timePickerHtml.includes('value="00"'));
});

test('computeDesktopPopoverLayout clamps edges, flips upward, handles modal backdrop scale, and flags offscreen triggers', () => {
  // 1. Standard downward placement inside viewport
  const downward = computeDesktopPopoverLayout(
    { left: 100, top: 120, right: 280, bottom: 160, width: 180, height: 40 },
    { left: 0, top: 0, right: 1280, bottom: 800 },
    { left: 0, top: 0, right: 1280, bottom: 800 },
  );
  assert.equal(downward.offscreen, false);
  assert.equal(downward.flipUpward, false);
  assert.equal(downward.left, 100);
  assert.equal(downward.width, 240);
  assert.equal(downward.top, 166);
  assert.equal(downward.bottom, null);
  assert.equal(downward.maxHeight, 290);

  // 2. Right-aligned narrow trigger aligns to trigger right edge without exceeding bounds
  const endAligned = computeDesktopPopoverLayout(
    { left: 1120, top: 100, right: 1220, bottom: 138, width: 100, height: 38 },
    { left: 0, top: 0, right: 1280, bottom: 800 },
    { left: 0, top: 0, right: 1280, bottom: 800 },
  );
  assert.equal(endAligned.left, 980);
  assert.equal(endAligned.width, 240);

  // 3. Near bottom of modal/viewport -> flips upward anchored relative to backdrop container
  const modalFlipped = computeDesktopPopoverLayout(
    { left: 400, top: 680, right: 660, bottom: 720, width: 260, height: 40 },
    { left: 320, top: 180, right: 960, bottom: 740 },
    { left: 0, top: 0, right: 1280, bottom: 800 },
    {
      container: { left: 20, top: 20, right: 1260, bottom: 780, scaleX: 1, scaleY: 1 },
    },
  );
  assert.equal(modalFlipped.offscreen, false);
  assert.equal(modalFlipped.flipUpward, true);
  assert.equal(modalFlipped.left, 380);
  assert.equal(modalFlipped.width, 260);
  assert.equal(modalFlipped.top, null);
  assert.equal(modalFlipped.bottom, 106);
  assert.equal(modalFlipped.maxHeight, 290);

  // 4. Scrolled completely above modal body clip bounds -> offscreen auto-close
  const scrolledOut = computeDesktopPopoverLayout(
    { left: 400, top: 110, right: 660, bottom: 150, width: 260, height: 40 },
    { left: 320, top: 180, right: 960, bottom: 740 },
    { left: 0, top: 0, right: 1280, bottom: 800 },
  );
  assert.equal(scrolledOut.offscreen, true);

  // 5. Fixed container resolution & padding-box coordinate measurement for desktop_micro_app
  const fakeBackdrop = { getAttribute: () => null };
  const fakeDesktopShell = { getAttribute: (name: string) => (name === 'data-host-channel' ? 'desktop_micro_app' : null) };
  const fakeLanShell = { getAttribute: (name: string) => (name === 'data-host-channel' ? 'lan_browser' : null) };
  assert.equal(resolveDesktopPopoverFixedContainer(fakeBackdrop, fakeDesktopShell), fakeBackdrop);
  assert.equal(resolveDesktopPopoverFixedContainer(null, fakeDesktopShell), fakeDesktopShell);
  assert.equal(resolveDesktopPopoverFixedContainer(null, fakeLanShell), null);
  assert.equal(resolveDesktopPopoverFixedContainer(null, {} as DocumentFragment), null);

  const measured = measureDesktopPopoverContainerCoords({
    getBoundingClientRect: () => ({ left: 100, top: 50, right: 500, bottom: 350, width: 400, height: 300 }),
    offsetWidth: 200,
    offsetHeight: 150,
    clientLeft: 2,
    clientTop: 3,
    clientWidth: 196,
    clientHeight: 144,
  });
  assert.deepEqual(measured, {
    left: 104,
    top: 56,
    right: 496,
    bottom: 344,
    scaleX: 2,
    scaleY: 2,
  });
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

test('MiCloud non-empty directory errors use the leading label, not the user path', () => {
  for (const label of ['私密目录', '私密相册目录', '私密笔记目录']) {
    assert.equal(isPrivateDirectoryNotEmptyMessage(`${label}非空，须选择空目录：/normal`), true);
    assert.equal(isPrivateDirectoryNotEmptyMessage(`目标目录非空，须选择空目录：/nas/${label}`), false);
  }
});

test('MiCloudBackup task overlap detection distinguishes same vs different destinations', () => {
  assert.equal(normalizeLogicalPath('/nas/pool0/u10001/data/Mi///'), '/nas/pool0/u10001/data/Mi');
  assert.equal(normalizeLogicalPath('/nas/pool0//u10001///data/Mi///'), '/nas/pool0/u10001/data/Mi');
  assert.equal(formatOverlapLabelPreview(['相机', '屏幕截图', '下载', '微信'], 2), '相机、屏幕截图 等 4 个相册');

  const baseTask: MiCloudTaskSummary = {
    id: 'task_a',
    name: '单相册任务',
    accountId: 'acct_1',
    accountLabel: '主账号',
    taskType: 'gallery',
    targetDir: '/nas/pool0/u10001/data/Mi',
    selectedAlbumIds: ['1', '2'],
    selectedSharedAlbumIds: ['sh_1'],
    includePrivateAlbum: true,
    privateParentPath: '/nas/pool0/u10001/data/Mi',
    privateFolderName: '私密',
    privateHideDot: true,
    privateEffectivePath: '/nas/pool0/u10001/data/Mi/.私密',
    dirPreset: 'album_flat',
    schedule: 'daily',
    dailyTime: '03:00',
    speedLimitKBps: 0,
    exifBackfillJpeg: false,
    enabled: true,
    syncedCount: 10,
    failedCount: 0,
    lastRunAt: null,
    lastRunStatus: 'succeeded',
    lastRunMessage: '',
    runtimeState: 'idle',
    progress: null,
  };
  const otherAcctTask: MiCloudTaskSummary = { ...baseTask, id: 'task_other_acct', accountId: 'acct_2' };

  // Same destination overlap (with duplicate and trailing slash normalization)
  const same = computeTaskOverlaps(
    {
      accountId: 'acct_1',
      targetDir: '/nas/pool0//u10001/data/Mi/',
      dirPreset: 'album_flat',
      selectedAlbumIds: ['1', '3'],
      selectedSharedAlbumIds: ['sh_1'],
      includePrivateAlbum: true,
      privateEffectivePath: '/nas/pool0/u10001/data/Mi/.私密/',
    },
    [baseTask, otherAcctTask],
    { sh_1: '家庭共享' },
  );
  assert.equal(same.length, 1);
  assert.equal(same[0].task.id, 'task_a');
  assert.deepEqual(same[0].sameDestLabels, ['相机', '家庭共享（共享）', '私密相册']);
  assert.deepEqual(same[0].diffDestLabels, []);

  // Different dirPreset / private path -> diffDestLabels
  const diff = computeTaskOverlaps(
    {
      accountId: 'acct_1',
      targetDir: '/nas/pool0/u10001/data/Mi',
      dirPreset: 'album_ym',
      selectedAlbumIds: ['1'],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: true,
      privateEffectivePath: '/nas/pool0/u10001/data/Other/.私密',
    },
    [baseTask],
  );
  assert.equal(diff.length, 1);
  assert.deepEqual(diff[0].sameDestLabels, []);
  assert.deepEqual(diff[0].diffDestLabels, ['相机', '私密相册']);

  // Editing self must not trigger overlap warning
  const selfOnly = computeTaskOverlaps(
    {
      id: 'task_a',
      accountId: 'acct_1',
      targetDir: '/nas/pool0/u10001/data/Mi',
      dirPreset: 'album_flat',
      selectedAlbumIds: ['1', '2'],
      selectedSharedAlbumIds: ['sh_1'],
      includePrivateAlbum: true,
      privateEffectivePath: '/nas/pool0/u10001/data/Mi/.私密',
    },
    [baseTask],
  );
  assert.equal(selfOnly.length, 0);

  // Disjoint mediaFilter (image vs video) must NOT trigger overlap warning
  const imgOnlyTask: MiCloudTaskSummary = { ...baseTask, id: 'task_img', mediaFilter: 'image' };
  const disjointVid = computeTaskOverlaps(
    {
      accountId: 'acct_1',
      targetDir: '/nas/pool0/u10001/data/Mi',
      dirPreset: 'album_flat',
      mediaFilter: 'video',
      selectedAlbumIds: ['1'],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [imgOnlyTask],
  );
  assert.equal(disjointVid.length, 0);

  // Overlapping mediaFilter (image vs all) and new preset ym_album mismatch
  const overlapAll = computeTaskOverlaps(
    {
      accountId: 'acct_1',
      targetDir: '/nas/pool0/u10001/data/Mi',
      dirPreset: 'ym_album',
      mediaFilter: 'all',
      selectedAlbumIds: ['1'],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [imgOnlyTask],
  );
  assert.equal(overlapAll.length, 1);
  assert.deepEqual(overlapAll[0].diffDestLabels, ['相机']);
});

test('MiCloud task cards keep the run status separate from outstanding failures', async () => {
  const { TaskRunStatus } = await import('../workbenches/micloudbackup/TaskRunStatus');
  const render = (lastRunStatus: string, failedCount: number, runtimeState: MiCloudTaskSummary['runtimeState'] = 'idle') =>
    renderToStaticMarkup(React.createElement(TaskRunStatus, {
      task: { id: 'task', lastRunStatus, failedCount, runtimeState }, onInspect: () => {},
    }));
  for (const [status, label] of [['succeeded', '上次运行成功'], ['e2ee_required', '需解锁 E2EE'],
    ['interrupted', '运行中断'], ['cancelled', '已停止']]) {
    const html = render(status, 3);
    assert.ok(html.includes(label));
    assert.match(html, /<button[^>]+>查看失败项（3 项待处理）<\/button>/);
  }
  assert.match(render('succeeded', 1, 'running'), /运行中/);
  assert.doesNotMatch(render('succeeded', 0), /待处理|<button/);
});

test('MiCloudBackup VerifyModal reload trigger and enqueue notices', () => {
  const summaryA = {
    taskId: 'task_1',
    mode: 'quick' as const,
    status: 'succeeded',
    checkedAt: 1700000100,
    totalChecked: 10,
    okCount: 7,
    missingCount: 1,
    mismatchCount: 2,
    suspectedCorruptedCount: 1,
    unreadableCount: 0,
    truncated: false,
  };
  const summaryB = {
    ...summaryA,
    checkedAt: 1700000200,
    okCount: 9,
    missingCount: 0,
    mismatchCount: 1,
    suspectedCorruptedCount: 0,
  };
  const keyA = getVerifySummaryFingerprint(summaryA);
  const keyB = getVerifySummaryFingerprint(summaryB);
  const keyPruned = getVerifySummaryFingerprint({ ...summaryA, prunedDeletedCount: 2 });
  assert.equal(getVerifySummaryFingerprint(null), 'none');
  assert.notEqual(keyA, keyB);
  assert.notEqual(keyA, keyPruned);

  const idleBase = {
    taskId: 'task_1',
    runtimeState: 'idle',
    summaryKey: 'none',
    latestVerifyRunMarker: '',
  };
  const recentRuns = [
    {
      runId: 'run_sync_2',
      taskId: 'task_1',
      accountId: 'acct_1',
      taskName: '相册',
      triggerType: 'manual',
      status: 'succeeded',
      startedAt: 1700000300,
      finishedAt: 1700000305,
      downloadedCount: 0,
      skippedCount: 5,
      failedCount: 0,
      bytesTransferred: 0,
      message: '无新增',
    },
    {
      runId: 'run_repair_1',
      taskId: 'task_1',
      accountId: 'acct_1',
      taskName: '相册',
      triggerType: 'repair',
      status: 'failed',
      startedAt: 1700000210,
      finishedAt: 1700000212,
      downloadedCount: 0,
      skippedCount: 0,
      failedCount: 1,
      bytesTransferred: 0,
      message: '异常补拉完成：成功 0，跳过 0，失败 1',
    },
    {
      runId: 'run_verify_other',
      taskId: 'task_2',
      accountId: 'acct_1',
      taskName: '其他',
      triggerType: 'verify',
      status: 'succeeded',
      startedAt: 1700000400,
      finishedAt: 1700000401,
      downloadedCount: 0,
      skippedCount: 1,
      failedCount: 0,
      bytesTransferred: 0,
      message: 'ok',
    },
  ];
  assert.equal(computeLatestVerifyRunMarker(recentRuns, 'task_1'), 'run_repair_1:failed:1700000212');
  assert.equal(computeLatestVerifyRunMarker(recentRuns, 'task_missing'), '');

  // Demo / fast verify: runtimeState stays idle, summary changes from none -> summaryA or A -> B
  assert.equal(
    shouldReloadVerifyReport(idleBase, { ...idleBase, summaryKey: keyA }),
    true,
  );
  assert.equal(
    shouldReloadVerifyReport(
      { ...idleBase, summaryKey: keyA },
      { ...idleBase, summaryKey: keyB },
    ),
    true,
  );
  // Same task, idle, unchanged summary & unchanged latestVerifyRunMarker -> do not reload and overwrite user selections
  assert.equal(
    shouldReloadVerifyReport(
      { ...idleBase, summaryKey: keyA, latestVerifyRunMarker: 'run_verify_0:partial:1700000100' },
      { ...idleBase, summaryKey: keyA, latestVerifyRunMarker: 'run_verify_0:partial:1700000100' },
    ),
    false,
  );
  // Fast 50050 / failed repair where summary counts do not change but latestVerifyRunMarker advances -> reload
  assert.equal(
    shouldReloadVerifyReport(
      { ...idleBase, summaryKey: keyA, latestVerifyRunMarker: 'run_verify_0:partial:1700000100' },
      { ...idleBase, summaryKey: keyA, latestVerifyRunMarker: 'run_repair_1:failed:1700000212' },
    ),
    true,
  );
  // Busy -> idle transition reloads
  assert.equal(
    shouldReloadVerifyReport(
      { ...idleBase, runtimeState: 'running', summaryKey: keyA },
      { ...idleBase, runtimeState: 'idle', summaryKey: keyA },
    ),
    true,
  );
  // Switching task reloads; empty taskId does not
  assert.equal(
    shouldReloadVerifyReport(idleBase, { ...idleBase, taskId: 'task_2' }),
    true,
  );
  assert.equal(
    shouldReloadVerifyReport(idleBase, { ...idleBase, taskId: '' }),
    false,
  );

  // Enqueue notices must handle queued: false accurately
  assert.equal(
    formatVerifyEnqueueNotice('相册', '已加入校验队列', { queued: true }),
    '已加入校验队列',
  );
  assert.equal(
    formatVerifyEnqueueNotice('相册', '已加入校验队列', { queued: false, alreadyRunning: true }),
    '「相册」正在执行中，请等待当前操作完成',
  );
  assert.equal(
    formatVerifyEnqueueNotice('相册', '已加入校验队列', { queued: false, alreadyQueued: true }),
    '「相册」已在队列中，请等待当前操作完成',
  );
  assert.equal(
    formatVerifyEnqueueNotice('相册', '已加入校验队列', { queued: false }),
    '该任务已在运行或排队中，请等待当前操作完成',
  );

  // Repair/forget action copy must match selected actions accurately
  const emptyCopy = resolveRepairActionCopy({ redownload: 0, overwrite: 0, copy: 0, forget: 0, total: 0 });
  assert.equal(emptyCopy.emptyHint, '未勾选任何处理项');
  assert.equal(emptyCopy.submitLabel, '开始补拉所选项 (0)');
  const forgetOnlyCopy = resolveRepairActionCopy({ redownload: 0, overwrite: 0, copy: 0, forget: 2, total: 2 });
  assert.equal(forgetOnlyCopy.submitLabel, '移除所选记录 (2)');
  assert.equal(forgetOnlyCopy.queuedNotice, '已将 2 项失效记录加入清理队列');
  const mixedCopy = resolveRepairActionCopy({ redownload: 1, overwrite: 0, copy: 0, forget: 2, total: 3 });
  assert.equal(mixedCopy.submitLabel, '执行所选处理 (3)');
  assert.equal(mixedCopy.queuedNotice, '已将 3 项异常处理加入队列');
  const repairOnlyCopy = resolveRepairActionCopy({ redownload: 1, overwrite: 1, copy: 1, forget: 0, total: 3 });
  assert.equal(repairOnlyCopy.submitLabel, '开始补拉所选项 (3)');
  assert.equal(repairOnlyCopy.queuedNotice, '已将 3 项异常文件加入补拉队列');

  // Status cause guidance and dynamic action consequences
  assert.match(getVerifyCauseGuidance({ status: 'missing', suspectedCorrupted: false }), /未找到/);
  assert.match(getVerifyCauseGuidance({ status: 'size_mismatch', suspectedCorrupted: true }), /损坏/);
  assert.match(getVerifyCauseGuidance({ status: 'size_mismatch', suspectedCorrupted: false }), /大小/);
  assert.match(getVerifyCauseGuidance({ status: 'sha1_mismatch', suspectedCorrupted: false }), /内容/);
  assert.match(getVerifyCauseGuidance({ status: 'unreadable', suspectedCorrupted: false }), /无法读取/);
  assert.match(
    getVerifyCauseGuidance({ status: 'size_mismatch', suspectedCorrupted: false, cloudDeleted: true }),
    /云端已删除/,
  );

  assert.match(
    getVerifyActionConsequence({ status: 'size_mismatch', suspectedCorrupted: false }, 'skip'),
    /保留本地文件/,
  );
  assert.match(
    getVerifyActionConsequence({ status: 'size_mismatch', suspectedCorrupted: false }, 'overwrite'),
    /替换本地文件/,
  );
  assert.match(
    getVerifyActionConsequence({ status: 'size_mismatch', suspectedCorrupted: false }, 'copy'),
    /保存为副本/,
  );
  assert.match(
    getVerifyActionConsequence({ status: 'missing', suspectedCorrupted: false }, 'redownload'),
    /重新下载/,
  );
  assert.match(
    getVerifyActionConsequence({ status: 'size_mismatch', suspectedCorrupted: false, cloudDeleted: true }, 'forget'),
    /同步账本/,
  );

  // Raw error code sanitization: only strip known delete/download-failure prefixes; never rewrite filenames
  assert.equal(
    sanitizeVerifyErrorMessage('云端录音已删除（50202），无法补拉；本地文件已保留', {
      status: 'size_mismatch',
      cloudDeleted: true,
    }),
    '',
  );
  assert.equal(
    sanitizeVerifyErrorMessage('云端录音已删除（50202），无法补拉；本地文件已保留'),
    '云端录音已删除，无法补拉；本地文件已保留',
  );
  assert.equal(
    sanitizeVerifyErrorMessage('云端文件已删除（50050），无法补拉；本地文件已保留'),
    '云端文件已删除，无法补拉；本地文件已保留',
  );
  assert.equal(
    sanitizeVerifyErrorMessage('下载失败（50301），请稍后重试'),
    '下载失败，请稍后重试',
  );
  const copyNumericFileMsg = '已将云端版本另存为副本 IMG_50202_cloud_attR4.png，但原附件仍异常';
  assert.equal(
    sanitizeVerifyErrorMessage(copyNumericFileMsg, { status: 'sha1_mismatch', cloudDeleted: false }),
    copyNumericFileMsg,
  );
  const copyParensFileMsg = '已将云端版本另存为副本 票据（2025）_cloud_attR4.png，但原附件仍异常';
  assert.equal(
    sanitizeVerifyErrorMessage(copyParensFileMsg, { status: 'sha1_mismatch', cloudDeleted: false }),
    copyParensFileMsg,
  );

  // Inline repair feedback formatting: only reports queued count, never predicts final resolution
  const queuedRepairFeedback = formatRepairFeedbackMessage({
    taskName: '主力相册每日备份',
    submittedCount: 1,
    allForget: false,
    resp: { queued: true },
  });
  assert.match(queuedRepairFeedback, /1 项/);
  assert.match(queuedRepairFeedback, /补拉队列/);
  assert.doesNotMatch(queuedRepairFeedback, /无剩余|通过校验/);

  const queuedForgetFeedback = formatRepairFeedbackMessage({
    taskName: '录音机备份',
    submittedCount: 2,
    allForget: true,
    resp: { queued: true },
  });
  assert.match(queuedForgetFeedback, /2 项/);
  assert.match(queuedForgetFeedback, /清理队列/);
  assert.doesNotMatch(queuedForgetFeedback, /无剩余/);

  const queuedMixedFeedback = formatRepairFeedbackMessage({
    taskName: '主力相册每日备份',
    submittedCount: 3,
    allForget: false,
    mixedActions: true,
    resp: { queued: true },
  });
  assert.match(queuedMixedFeedback, /3 项/);
  assert.match(queuedMixedFeedback, /处理队列/);

  const busyFeedback = formatRepairFeedbackMessage({
    taskName: '主力相册每日备份',
    submittedCount: 2,
    allForget: false,
    resp: { queued: false, alreadyRunning: true },
  });
  assert.equal(busyFeedback, '「主力相册每日备份」正在执行中，请等待当前操作完成');

  // Aggregate anomaly count & empty/truncated summary resolution
  assert.equal(getVerifyRemainingAnomalyCount(null), 0);
  assert.equal(
    getVerifyRemainingAnomalyCount({ missingCount: 1, mismatchCount: 2, unreadableCount: 1 }),
    4,
  );

  const truncatedRemaining = resolveVerifyEmptySummary(
    {
      totalChecked: 2001,
      missingCount: 1,
      mismatchCount: 0,
      unreadableCount: 0,
      truncated: true,
    },
    1,
  );
  assert.equal(truncatedRemaining.tone, 'warn');
  assert.match(truncatedRemaining.text, /仍有 1 项异常/);
  assert.match(truncatedRemaining.text, /重新校验/);
  assert.doesNotMatch(truncatedRemaining.text, /通过校验|无异常/);

  const nonTruncatedRemaining = resolveVerifyEmptySummary(
    {
      totalChecked: 10,
      missingCount: 0,
      mismatchCount: 0,
      unreadableCount: 2,
      truncated: false,
    },
    0,
  );
  assert.equal(nonTruncatedRemaining.tone, 'warn');
  assert.match(nonTruncatedRemaining.text, /仍有 2 项异常/);
  assert.match(nonTruncatedRemaining.text, /重新校验/);
  assert.doesNotMatch(nonTruncatedRemaining.text, /通过校验|无异常/);

  const cleanWithPendingFailed = resolveVerifyEmptySummary(
    {
      totalChecked: 120,
      missingCount: 0,
      mismatchCount: 0,
      unreadableCount: 0,
      truncated: false,
    },
    1,
  );
  assert.equal(cleanWithPendingFailed.tone, 'info');
  assert.match(cleanWithPendingFailed.text, /已同步部分均通过校验/);
  assert.match(cleanWithPendingFailed.text, /查看任务失败项 \(1\)/);

  const allClean = resolveVerifyEmptySummary(
    {
      totalChecked: 120,
      missingCount: 0,
      mismatchCount: 0,
      unreadableCount: 0,
      prunedDeletedCount: 2,
      truncated: false,
    },
    0,
  );
  assert.equal(allClean.tone, 'info');
  assert.match(allClean.text, /全部完好无异常/);
  assert.match(allClean.text, /已清理 2 条/);
});

test('MiCloudBackup realtime trigger label and account status badges', () => {
  assert.equal(triggerLabel('realtime'), '实时');
  assert.deepEqual(realtimeStatusMeta('connected'), { label: '实时监听中', tone: 'success' });
  assert.deepEqual(realtimeStatusMeta('connecting'), { label: '实时连接中', tone: 'primary' });
  assert.deepEqual(realtimeStatusMeta('reconnecting'), { label: '实时重连中', tone: 'warning' });
  assert.deepEqual(realtimeStatusMeta('auth_expired'), { label: '实时需重登', tone: 'danger' });
  assert.equal(realtimeStatusMeta('unknown'), null);
  assert.equal(realtimeStatusMeta('disabled'), null);
  assert.equal(realtimeStatusMeta(undefined), null);
  assert.equal(formatTimestamp(1e20), '—');
});

test('MiCloudBackup account filter state handles 0/1/2+ accounts, deletion fallback, and filtering', () => {
  const mkAcct = (id: string, nickname: string, maskedUserId: string): MiCloudAccountSummary => ({
    accountId: id,
    nickname,
    maskedUserId,
    status: 'ok',
    loginMethod: 'qr',
    quotaUsedBytes: 0,
    quotaTotalBytes: 100,
    quotaLevel: '',
    quotaStatus: 'none',
    e2eeStatus: 'closed',
    e2eeUnlocked: false,
    maxAppKeyVersion: null,
    localMaxAppKeyVersion: null,
    lastCheckAt: null,
    lastError: '',
  });
  const a1 = mkAcct('a1', '主力账号', '***1001');
  const a2 = mkAcct('a2', '备用账号', '***2002');

  const zero = deriveAccountFilterState([], 'a1');
  assert.equal(zero.showPicker, false);
  assert.equal(zero.effectiveAccountId, 'all');
  assert.deepEqual(zero.options, []);

  const one = deriveAccountFilterState([a1], 'all');
  assert.equal(one.showPicker, true);
  assert.equal(one.effectiveAccountId, 'a1');
  assert.equal(one.isFilteredToSingleOfMany, false);
  assert.equal(one.triggerText, '主力账号');
  assert.deepEqual(one.options, [{ value: 'a1', label: '主力账号', description: 'ID：***1001' }]);

  const multiAll = deriveAccountFilterState([a1, a2], 'all');
  assert.equal(multiAll.showPicker, true);
  assert.equal(multiAll.effectiveAccountId, 'all');
  assert.equal(multiAll.isFilteredToSingleOfMany, false);
  assert.equal(multiAll.triggerText, '全部账号');
  assert.equal(multiAll.options.length, 3);
  assert.equal(multiAll.options[0].value, 'all');
  assert.equal(multiAll.options[0].label, '全部小米账号');
  assert.equal(multiAll.options[1].label, '主力账号');
  assert.equal(multiAll.options[1].description, 'ID：***1001');

  const multiOne = deriveAccountFilterState([a1, a2], 'a2');
  assert.equal(multiOne.effectiveAccountId, 'a2');
  assert.equal(multiOne.isFilteredToSingleOfMany, true);
  assert.equal(multiOne.triggerText, '备用账号');

  const removedFallback = deriveAccountFilterState([a1, a2], 'deleted_acct');
  assert.equal(removedFallback.effectiveAccountId, 'all');
  assert.equal(removedFallback.isFilteredToSingleOfMany, false);

  const mkTask = (id: string, accountId: string) => ({ id, accountId }) as MiCloudTaskSummary;
  const tasks = [mkTask('t1', 'a1'), mkTask('t2', 'a2'), mkTask('t_orphan', 'removed')];
  assert.deepEqual(filterTasksByAccount(tasks, [a1, a2], 'a1').map((t) => t.id), ['t1']);
  assert.deepEqual(filterTasksByAccount(tasks, [a1, a2], 'all').map((t) => t.id), ['t1', 't2', 't_orphan']);
  assert.deepEqual(filterTasksByAccount([mkTask('t1', 'a1'), mkTask('t_orphan', 'removed')], [a1], 'a1').map((t) => t.id), ['t1', 't_orphan']);

  const mkRun = (runId: string, accountId: string) => ({ runId, accountId }) as MiCloudRunRecord;
  const runs = [mkRun('r1', 'a1'), mkRun('r2', 'a2'), mkRun('r_orphan', 'removed')];
  assert.deepEqual(filterRunsByAccount(runs, [a1, a2], 'a2').map((r) => r.runId), ['r2']);
  assert.deepEqual(filterRunsByAccount(runs, [a1, a2], 'all').map((r) => r.runId), ['r1', 'r2', 'r_orphan']);
  assert.deepEqual(filterRunsByAccount([mkRun('r1', 'a1'), mkRun('r_orphan', 'removed')], [a1], 'a1').map((r) => r.runId), ['r1', 'r_orphan']);

  assert.equal(normalizeRunHistoryLimit(30), 30);
  assert.equal(normalizeRunHistoryLimit(50), 50);
  assert.equal(normalizeRunHistoryLimit(100), 100);
  assert.equal(normalizeRunHistoryLimit(75), 30);
  assert.equal(normalizeRunHistoryLimit(undefined), 30);

  const rOk = { runId: 'ok', accountId: 'a1', status: 'succeeded', failedCount: 0 } as MiCloudRunRecord;
  const rOkWithFailed = { runId: 'okf', accountId: 'a1', status: 'succeeded', failedCount: 1 } as MiCloudRunRecord;
  const rPartial = { runId: 'pt', accountId: 'a1', status: 'partial', failedCount: 2 } as MiCloudRunRecord;
  const rFail = { runId: 'fl', accountId: 'a1', status: 'failed', failedCount: 0 } as MiCloudRunRecord;
  const rCancel = { runId: 'cc', accountId: 'a1', status: 'cancelled', failedCount: 0 } as MiCloudRunRecord;
  assert.equal(classifyRunStatusBucket(rOk), 'completed');
  assert.equal(classifyRunStatusBucket(rOkWithFailed), 'error');
  assert.equal(classifyRunStatusBucket(rPartial), 'error');
  assert.equal(classifyRunStatusBucket(rFail), 'error');
  assert.equal(classifyRunStatusBucket(rCancel), 'other');
  const statusList = [rOk, rOkWithFailed, rPartial, rFail, rCancel];
  assert.deepEqual(filterRunsByStatus(statusList, 'all').map((r) => r.runId), ['ok', 'okf', 'pt', 'fl', 'cc']);
  assert.deepEqual(filterRunsByStatus(statusList, 'completed').map((r) => r.runId), ['ok']);
  assert.deepEqual(filterRunsByStatus(statusList, 'error').map((r) => r.runId), ['okf', 'pt', 'fl']);

  const nowMs = new Date(2026, 11, 27, 18, 0, 0).getTime();
  assert.equal(formatCompactTimestamp(null, nowMs), '从未');
  assert.equal(formatCompactTimestamp(undefined, nowMs), '从未');
  assert.equal(formatCompactTimestamp(Number.NaN, nowMs), '从未');
  assert.equal(formatCompactTimestamp(new Date(2026, 11, 27, 16, 8, 0).getTime() / 1000, nowMs), '12-27 16:08');
  assert.equal(formatCompactTimestamp(new Date(2025, 11, 27, 9, 5, 0).getTime() / 1000, nowMs), '2025-12-27 09:05');
  assert.equal(formatIsoTimestamp(null), null);
  assert.equal(formatIsoTimestamp(undefined), null);
  assert.equal(formatIsoTimestamp(0), null);
  assert.equal(formatIsoTimestamp(Number.NaN), null);
  assert.equal(formatIsoTimestamp(1e20), null);
  assert.equal(formatIsoTimestamp(Date.UTC(2026, 11, 27, 8, 8, 0) / 1000), '2026-12-27T08:08:00.000Z');

  assert.equal(shouldAllowRunMessageExpand(''), false);
  assert.equal(shouldAllowRunMessageExpand('   '), false);
  assert.equal(shouldAllowRunMessageExpand('备份完成：新增 2，跳过 108'), false);
  assert.equal(shouldAllowRunMessageExpand('a'.repeat(36)), false);
  assert.equal(shouldAllowRunMessageExpand('a'.repeat(37)), true);
  assert.equal(shouldAllowRunMessageExpand('第一行\n第二行'), true);

  assert.deepEqual(toggleTaskSelection(['t1'], 't2'), ['t1', 't2']);
  assert.deepEqual(toggleTaskSelection(['t1', 't2'], 't1'), ['t2']);
  assert.deepEqual(invertTaskSelection(['t1', 't2', 't3'], ['t2']), ['t1', 't3']);
  assert.deepEqual(invertTaskSelection(['t1', 't2'], []), ['t1', 't2']);
  assert.deepEqual(pruneTaskSelection(['t1', 't3'], ['t1', 't2', 't3']), ['t1', 't3']);

  assert.equal(
    formatBatchTaskActionToast('run', { succeeded: 2, skippedActive: 1, failed: 0 }),
    '已将 2 个任务加入备份队列，1 个已在运行或排队中',
  );
  assert.equal(
    formatBatchTaskActionToast('verify_quick', { succeeded: 1, skippedActive: 0, failed: 1 }),
    '已将 1 个任务加入快速校验队列，1 个失败',
  );
  assert.equal(
    formatBatchTaskActionToast('verify_deep', { succeeded: 3, skippedActive: 0, failed: 0 }),
    '已将 3 个任务加入深度校验队列',
  );
  assert.equal(
    formatBatchTaskActionToast('delete', { succeeded: 2, skippedActive: 0, failed: 0 }),
    '已删除 2 个备份任务（NAS 已备份文件保持不变）',
  );
  assert.equal(
    formatBatchTaskActionToast('delete', { succeeded: 1, skippedActive: 0, failed: 2 }),
    '已删除 1 个备份任务，2 个删除失败',
  );
  assert.equal(
    formatBatchTaskActionToast('delete', { succeeded: 0, skippedActive: 0, failed: 1 }),
    '删除失败（1 个任务未能删除）',
  );

  const toolbarMetrics = {
    fullLeftWidth: 215,
    compactLeftWidth: 118,
    fullRightWidth: 215,
    minGap: 12,
  };
  assert.equal(resolveBatchToolbarMode(540, toolbarMetrics), 'full');
  assert.equal(resolveBatchToolbarMode(442, toolbarMetrics), 'full');
  assert.equal(resolveBatchToolbarMode(441, toolbarMetrics), 'collapse-left');
  assert.equal(resolveBatchToolbarMode(345, toolbarMetrics), 'collapse-left');
  assert.equal(resolveBatchToolbarMode(344, toolbarMetrics), 'collapse-both');
  assert.equal(resolveBatchToolbarMode(0, toolbarMetrics), 'full');
  assert.equal(resolveBatchToolbarMode(Number.NaN, toolbarMetrics), 'full');
});

test('MiCloudBackup recorder labels, presets, and overlap isolation', () => {
  assert.equal(taskTypeLabel('gallery'), '云相册');
  assert.equal(taskTypeLabel('recorder'), '云录音');
  assert.equal(recorderCategoryLabel('recorder'), '普通录音');
  assert.equal(recorderCategoryLabel('phonecall'), '通话录音');
  assert.equal(recorderCategoryLabel('fm'), 'FM 录音');
  assert.equal(recorderCategoryLabel('app'), '应用录音');
  assert.equal(formatRecorderCategoriesSummary(['recorder', 'phonecall', 'fm', 'app']), '全部 4 类（普通 / 通话 / FM / 应用）');
  assert.equal(formatRecorderCategoriesSummary(['phonecall', 'app']), '通话录音、应用录音');
  assert.equal(dirPresetLabel('category_ym'), '分类 / 年-月 / 文件名');
  assert.equal(dirPresetLabel('category_flat'), '分类 / 文件名');
  assert.equal(dirPresetLabel('ym_category'), '年-月 / 分类 / 文件名');
  assert.equal(dirPresetLabel('ym_flat'), '年 / 月 / 文件名');
  assert.equal(dirPresetLabel('ym_flat', 'gallery'), '年 / 月 / 文件名');
  assert.equal(dirPresetLabel('ym_flat', 'recorder'), '年-月 / 文件名');
  assert.equal(dirPresetLabel('flat'), '平铺目录');

  const galleryTask: MiCloudTaskSummary = {
    id: 'g1',
    name: '相册',
    accountId: 'a1',
    accountLabel: '账号1',
    taskType: 'gallery',
    targetDir: '/nas/pool0/u10001/data/Mi',
    selectedAlbumIds: ['1'],
    selectedSharedAlbumIds: [],
    includePrivateAlbum: false,
    privateParentPath: '',
    privateFolderName: '',
    privateHideDot: true,
    privateEffectivePath: '',
    dirPreset: 'flat',
    schedule: 'manual',
    dailyTime: '03:00',
    speedLimitKBps: 0,
    exifBackfillJpeg: false,
    enabled: true,
    syncedCount: 0,
    failedCount: 0,
    lastRunAt: null,
    lastRunStatus: '',
    lastRunMessage: '',
    runtimeState: 'idle',
    progress: null,
  };
  const recTaskSame: MiCloudTaskSummary = {
    ...galleryTask,
    id: 'r1',
    name: '录音A',
    taskType: 'recorder',
    selectedAlbumIds: [],
    selectedCategories: ['phonecall', 'app'],
    dirPreset: 'category_ym',
  };
  const recTaskDiff: MiCloudTaskSummary = {
    ...recTaskSame,
    id: 'r2',
    name: '录音B',
    dirPreset: 'flat',
    selectedCategories: ['phonecall', 'fm'],
  };
  assert.equal(
    computeTaskOverlaps(
      {
        taskType: 'recorder',
        accountId: 'a1',
        targetDir: '/nas/pool0/u10001/data/Mi',
        dirPreset: 'category_ym',
        selectedAlbumIds: [],
        selectedSharedAlbumIds: [],
        selectedCategories: ['phonecall'],
        includePrivateAlbum: false,
        privateEffectivePath: '',
      },
      [galleryTask, recTaskSame, recTaskDiff],
    ).length,
    2,
  );
  const overlaps = computeTaskOverlaps(
    {
      taskType: 'recorder',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/Mi',
      dirPreset: 'category_ym',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      selectedCategories: ['phonecall', 'app'],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [galleryTask, recTaskSame, recTaskDiff],
  );
  assert.deepEqual(overlaps.find((o) => o.task.id === 'r1')?.sameDestLabels, ['通话录音', '应用录音']);
  assert.deepEqual(overlaps.find((o) => o.task.id === 'r2')?.diffDestLabels, ['通话录音']);
  assert.equal(overlaps.some((o) => o.task.id === 'g1'), false);
  assert.equal(
    formatOverlapLabelPreview(['普通录音', '通话录音', 'FM 录音', '应用录音'], 3, '个分类'),
    '普通录音、通话录音、FM 录音 等 4 个分类',
  );
});

test('MiCloudBackup directory conflict checks cover cross-type, nesting, case-insensitivity and private paths', () => {
  assert.equal(pathsOverlap('/nas/pool0/u10001/data/Notes', '/nas/pool0/u10001/data/notes/todos'), true);
  assert.equal(pathsOverlap('/nas/pool0/u10001/data/notes', '/nas/pool0/u10001/data/notes2'), false);

  const noteTask: MiCloudTaskSummary = {
    id: 'n1',
    name: '云笔记主任务',
    accountId: 'a1',
    accountLabel: '账号1',
    taskType: 'note',
    targetDir: '/nas/pool0/u10001/data/Notes',
    selectedAlbumIds: [],
    selectedSharedAlbumIds: [],
    includePrivateAlbum: false,
    includePrivateNotes: true,
    privateParentPath: '/nas/pool0/u10001/data/Notes',
    privateFolderName: '私密笔记',
    privateHideDot: true,
    privateEffectivePath: '/nas/pool0/u10001/data/Notes/.私密笔记',
    dirPreset: 'album_flat',
    schedule: 'manual',
    dailyTime: '03:00',
    speedLimitKBps: 0,
    exifBackfillJpeg: false,
    enabled: true,
    syncedCount: 0,
    failedCount: 0,
    lastRunAt: null,
    lastRunStatus: '',
    lastRunMessage: '',
    runtimeState: 'idle',
    progress: null,
  };
  const galleryTask: MiCloudTaskSummary = {
    ...noteTask,
    id: 'g1',
    name: '相册任务',
    taskType: 'gallery',
    targetDir: '/nas/pool0/u10001/data/Photos',
    selectedAlbumIds: ['1'],
    includePrivateAlbum: true,
    includePrivateNotes: false,
    privateEffectivePath: '/nas/pool0/u10001/data/Photos/.私密',
  };

  // Editing self with its own hidden dot-private folder under targetDir must NOT conflict
  const selfConflicts = computeDirectoryConflicts(
    {
      id: 'n1',
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/Notes',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: true,
      privateEffectivePath: '/nas/pool0/u10001/data/Notes/.私密笔记',
    },
    [noteTask, galleryTask],
  );
  assert.equal(selfConflicts.length, 0);

  // Cross-type + case-insensitive nested directory conflict is caught
  const cross = computeDirectoryConflicts(
    {
      taskType: 'contact',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/notes/contacts',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [noteTask, galleryTask],
  );
  assert.equal(cross.length, 1);
  assert.equal(cross[0].task.id, 'n1');
  assert.equal(cross[0].reason, 'cross_type');

  // Private path collision across types (note private -> gallery private) is caught
  const privCollide = computeDirectoryConflicts(
    {
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/OtherNotes',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: true,
      privateEffectivePath: '/nas/pool0/u10001/data/photos/.私密',
    },
    [noteTask, galleryTask],
  );
  assert.equal(privCollide.length, 1);
  assert.equal(privCollide[0].task.id, 'g1');
  assert.equal(privCollide[0].reason, 'cross_type');

  // Same-type case-insensitive overlap is classified as sameDestLabels
  const caseSame = computeTaskOverlaps(
    {
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/notes',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [noteTask],
  );
  assert.deepEqual(caseSame[0]?.sameDestLabels, ['云笔记']);

  // Cross-type direct hidden child of another task's targetDir must NOT be exempted
  const gSharedPriv: MiCloudTaskSummary = {
    ...galleryTask,
    id: 'g_shared',
    privateEffectivePath: '/nas/pool0/u10001/data/Shared/.私密相册',
  };
  const crossHidden1 = computeDirectoryConflicts(
    {
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/Shared',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [gSharedPriv],
  );
  assert.equal(crossHidden1.length, 1);
  assert.equal(crossHidden1[0].reason, 'private_collision');

  const crossHidden2 = computeDirectoryConflicts(
    {
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/OtherNotes',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: true,
      privateEffectivePath: '/nas/pool0/u10001/data/Photos/.私密笔记',
    },
    [galleryTask],
  );
  assert.equal(crossHidden2.length, 1);
  assert.equal(crossHidden2[0].reason, 'private_collision');
  assert.equal(crossHidden2[0].blocking, true);
  assert.equal(crossHidden1[0].blocking, true);
  assert.equal(cross[0].blocking, true);
  assert.equal(privCollide[0].blocking, true);

  // Same-type nested & exact-same conflicts are now blocking under unified exclusivity
  const sameNested = computeDirectoryConflicts(
    {
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/Notes/sub',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [noteTask],
  );
  assert.equal(sameNested.length, 1);
  assert.equal(sameNested[0].blocking, true);

  const sameExact = computeDirectoryConflicts(
    {
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/Notes',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [noteTask],
  );
  assert.equal(sameExact.length, 1);
  assert.equal(sameExact[0].reason, 'same_type');
  assert.equal(sameExact[0].blocking, true);

  // NFC, casefold (ß/SS), & trailing dot/space SMB path equivalence + intra-task private checks
  assert.equal(pathsOverlap('/nas/pool0/u10001/data/Café ', '/nas/pool0/u10001/data/Cafe\u0301/sub'), true);
  assert.equal(pathsOverlap('/nas/pool0/u10001/data/Straße', '/nas/pool0/u10001/data/STRASSE/sub'), true);
  assert.ok(computeIntraTaskPrivateConflict('note', '/nas/pool0/u10001/data/Notes', '/nas/pool0/u10001/data/Notes'));
  assert.ok(computeIntraTaskPrivateConflict('note', '/nas/pool0/u10001/data/Notes', '/nas/pool0/u10001/data/Notes/todos'));
  assert.ok(computeIntraTaskPrivateConflict('note', '/nas/pool0/u10001/data/Notes', '/nas/pool0/u10001/data/Notes/_history'));
  assert.equal(computeIntraTaskPrivateConflict('note', '/nas/pool0/u10001/data/Notes', '/nas/pool0/u10001/data/Notes/.私密'), null);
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

test('only a changed recorded custom Compose digest reopens a confirmed challenge', () => {
  const challenge = parseHostPrivilegeConfirmPayload({
    errorCode: 'HOST_PRIVILEGE_CONFIRM_REQUIRED', actionKind: 'compose_engine_install', sourceMode: 'custom',
    digestTrustSource: 'host_privileged_recorded_sha256', actualSha256: 'b'.repeat(64),
  }, 'compose_engine_install')!;
  assert.equal(needsNewComposeDigestConfirmation(challenge, 'a'.repeat(64)), true);
  assert.equal(needsNewComposeDigestConfirmation(challenge, 'b'.repeat(64)), false);
  assert.equal(needsNewComposeDigestConfirmation({ ...challenge, actionKind: 'compose_up' }, 'a'.repeat(64)), false);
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

test('rebuild opens as a task-creation confirmation instead of pre-scanning directories', async () => {
  const { RebuildModal } = await import('../workbenches/micloudbackup/RebuildModal');
  const html = renderToStaticMarkup(React.createElement(RebuildModal, {
    draft: { targetDir: '/nas/pool0/u12345/data/Photos' },
    accountLabel: '合成账号', onClose: () => {}, onSubmitted: () => {},
  }));
  assert.match(html, /data-testid="mcb-rebuild-dialog"/);
  assert.match(html, /后台核对并继续同步/);
  assert.match(html, /一致文件核验后直接入库/);
  assert.match(html, /重名但内容不一致的文件原样保留/);
  assert.match(html, /type="checkbox"[^>]*data-testid="mcb-rebuild-explicit-confirm"/);
  assert.match(html, /disabled="" data-testid="mcb-rebuild-confirm"/);
  assert.doesNotMatch(html, /mcb-rebuild-scan|完整扫描|尚未取得可计算的总量/);
});

test('rebuild conflict choices submit only chosen items or a compact all-pending default with visible overrides', async () => {
  const { buildConflictRequest } = await import('../workbenches/micloudbackup/FailedItemsModal');
  const base = { albumId:'synthetic', isShared:false, fileName:'name', errorMessage:'合成数据', attempts:1, updatedAt:0 };
  const items = [
    { ...base, itemId:'media', errorCode:'REBUILD_CONFLICT', allowedDecisions:['keep_cloud','keep_local','keep_both'] as const },
    { ...base, itemId:'folder', errorCode:'REBUILD_TYPE_CONFLICT', allowedDecisions:['keep_local'] as const },
    { ...base, itemId:'ordinary', errorCode:'NETWORK_ERROR', allowedDecisions:[] as const },
  ].map(item => ({ ...item, allowedDecisions:[...item.allowedDecisions] }));
  assert.equal(buildConflictRequest('task', items, 2100, '', new Map()), null);
  assert.deepEqual(buildConflictRequest('task', items, 2100, '', new Map([['media','keep_both'], ['ordinary','keep_cloud']])),
    {taskId:'task',actions:[{itemId:'media',action:'keep_both'}]});
  assert.equal(buildConflictRequest('task', items, 2100, 'keep_cloud', new Map()), null);
  assert.deepEqual(buildConflictRequest('task', items, 2100, 'keep_cloud', new Map([['folder','keep_local']])),
    {taskId:'task',defaultAction:'keep_cloud',actions:[{itemId:'folder',action:'keep_local'}]});
  assert.deepEqual(buildConflictRequest('task', items, 2100, 'keep_local', new Map()),
    {taskId:'task',defaultAction:'keep_local',actions:[]});
});

test('labeled buttons use SrOnly context spans and count badges hide decorative text from AT', async () => {
  const { SrOnly } = await import('../components/SrOnly');
  const { CountBadge } = await import('../components/CountBadge');
  const { PluginCard } = await import('../components/PluginCard');
  const { WebAppSection } = await import('../components/WebAppSection');
  const { OfficialAppsMonitor } = await import('../components/OfficialAppsMonitor');
  const { NvrTimelineBar } = await import('../workbenches/nvr/NvrTimelineBar');

  const indexCss = fs.readFileSync(path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../index.css'), 'utf8');
  assert.match(indexCss, /\.hg-sr-only\s*\{[^}]*position:\s*absolute;/s);

  assert.equal(renderToStaticMarkup(React.createElement(SrOnly, null, '：测试')), '<span class="hg-sr-only">：测试</span>');
  assert.equal(renderToStaticMarkup(React.createElement(CountBadge, { text: '' })), '');
  assert.equal(
    renderToStaticMarkup(React.createElement(CountBadge, { text: '99+', tone: 'danger', testId: 'badge-test' })),
    '<span class="hg-notif-badge is-danger hg-tabular-nums" aria-hidden="true" data-testid="badge-test">99+</span>',
  );

  const noop = () => undefined;
  const noopAsync = async () => undefined;
  const managedPkg = {
    id: 'dockerctl',
    name: 'Docker 控制台',
    category: 'container',
    description: 'desc',
    version: '1.0.0',
    installedVersion: '1.0.0',
    status: 'installed',
    managed: true,
    entryUrl: '/api/plugins/dockerctl/',
    projectedToOfficialMarket: false,
  } as unknown as Parameters<typeof PluginCard>[0]['pkg'];
  const cardHtml = renderToStaticMarkup(React.createElement(PluginCard, {
    pkg: managedPkg,
    iconUrl: './icon.png',
    busyAction: null,
    onCancelDownload: noopAsync,
    onInstallOrUpdate: noop,
    onRequestUninstall: noop,
    onToggleProjection: noop,
    onOpenPlugin: noop,
    onOpenInfo: noop,
    onShowSignature: noop,
  }));
  const openBtn = cardHtml.match(/<button[^>]*hg-btn-open-main[^>]*>.*?<\/button>/)?.[0] ?? '';
  assert.doesNotMatch(openBtn, /\baria-label=/);
  assert.ok(openBtn.includes('<span>打开插件</span><span class="hg-sr-only">：Docker 控制台</span>'));

  const externalPkg = {
    ...managedPkg,
    id: 'extdemo',
    name: '外部插件',
    status: 'external',
    managed: false,
  } as unknown as Parameters<typeof PluginCard>[0]['pkg'];
  const extHtml = renderToStaticMarkup(React.createElement(PluginCard, {
    pkg: externalPkg,
    iconUrl: './icon.png',
    busyAction: null,
    onCancelDownload: noopAsync,
    onInstallOrUpdate: noop,
    onRequestUninstall: noop,
    onToggleProjection: noop,
    onOpenPlugin: noop,
    onOpenInfo: noop,
    onShowSignature: noop,
  }));
  assert.doesNotMatch(extHtml, /aria-label="打开外部已安装插件/);
  assert.doesNotMatch(extHtml, /aria-label="查看 外部插件 插件信息"/);
  assert.ok(extHtml.includes('<span>打开插件</span><span class="hg-sr-only">：外部已安装插件 外部插件</span>'));
  assert.ok(extHtml.includes('<span>插件信息</span><span class="hg-sr-only">：外部插件</span>'));

  const prevWindow = (globalThis as { window?: unknown }).window;
  (globalThis as { window?: unknown }).window = { location: { hostname: '192.0.2.10' } };
  let webAppHtml = '';
  try {
    webAppHtml = renderToStaticMarkup(React.createElement(WebAppSection, {
      apps: [{
        key: 'jellyfin',
        name: 'Jellyfin',
        description: 'Media',
        category: 'media',
        openMode: 'lan_direct',
        pinned: false,
        target: { host: '127.0.0.1', port: 8096, scheme: 'http', entryPath: '/' },
      } as unknown as Parameters<typeof WebAppSection>[0]['apps'][number]],
      loading: false,
      busyKey: null,
      hostChannel: 'lan_browser',
      hubUrl: (p: string) => p,
      onAddCard: noop,
      onEditCard: noop,
      onTogglePin: noopAsync,
      onDeleteCard: async () => true,
    }));
  } finally {
    if (prevWindow === undefined) {
      delete (globalThis as { window?: unknown }).window;
    } else {
      (globalThis as { window?: unknown }).window = prevWindow;
    }
  }
  assert.doesNotMatch(webAppHtml, /aria-label="局域网直连打开/);
  assert.ok(webAppHtml.includes('<span>局域网打开</span><span class="hg-sr-only">：Jellyfin</span>'));

  const folderHtml = renderToStaticMarkup(React.createElement(FolderBrowserModal, {
    modalId: 'a11y-copy',
    title: '选择目录',
    storageLabel: 'NAS',
    directories: ['/nas/pool0/u10001/data'],
    initialPath: '/nas/pool0/u10001/data',
    onCancel: noop,
    onConfirm: noop,
  }));
  const copyBtn = folderHtml.match(/<button[^>]*data-testid="folder-browser-copy-btn"[^>]*>.*?<\/button>/)?.[0] ?? '';
  assert.match(copyBtn, /\baria-label="复制路径（当前目录）"/);
  assert.ok(copyBtn.includes('<span class="hg-folder-btn-label">复制路径</span>'));
  assert.doesNotMatch(copyBtn, /hg-sr-only/);

  const monitorHtml = renderToStaticMarkup(React.createElement(OfficialAppsMonitor, {
    apps: [
      { id: 'xunlei', name: '迅雷下载', status: 'running' },
      { id: 'baidunetdisk', name: '百度网盘', status: 'running' },
    ],
  }));
  const triggerBtn = monitorHtml.match(/<button[^>]*data-testid="official-apps-normal-trigger"[^>]*>.*?<\/button>/)?.[0] ?? '';
  assert.doesNotMatch(triggerBtn, /\baria-label=/);
  assert.ok(triggerBtn.includes('<span data-testid="official-apps-normal-count">+2</span><span class="hg-sr-only"> 个正常运行中的应用，点击查看列表</span>'));

  const timelineHtml = renderToStaticMarkup(React.createElement(NvrTimelineBar, {
    timeMs: Date.parse('2026-04-21T10:00:00Z'),
    selectedDate: '2026-04-21',
    deviceToday: '2026-04-21',
    recordedDays: ['2026-04-21'],
    bounds: { firstStart: '2026-04-21T00:00:00Z', lastEnd: '2026-04-21T12:00:00Z' },
    cacheKey: 'cam1',
    loadCoverage: async () => [],
    onSelectDate: noop,
    onSeek: noop,
    onLatest: noop,
  }));
  const dateBtn = timelineHtml.match(/<button[^>]*data-date="2026-04-21"[^>]*>.*?<\/button>/)?.[0] ?? '';
  assert.doesNotMatch(dateBtn, /\baria-label=/);
  assert.match(dateBtn, /<span>[^<]+<\/span><b>21<\/b><span class="hg-sr-only">（2026-04-21，有录像）<\/span>/);
});

test('SegmentedControl defaults to radiogroup and links tablist tabs to tabpanels with deterministic IDs', async () => {
  const {
    SegmentedControl,
    SegmentedTabPanel,
    segmentedPanelId,
    segmentedTabId,
  } = await import('../components/SegmentedControl');
  const noop = () => {};

  const radioHtml = renderToStaticMarkup(React.createElement(SegmentedControl, {
    ariaLabel: '状态筛选',
    value: 'all',
    onChange: noop,
    options: [
      { id: 'all', label: '全部' },
      { id: 'active', label: '进行中' },
    ],
  }));
  assert.match(radioHtml, /role="radiogroup"/);
  assert.match(radioHtml, /role="radio"[^>]*aria-checked="true"/);
  assert.doesNotMatch(radioHtml, /role="tablist"|role="tab"|aria-controls=/);
  assert.doesNotMatch(radioHtml, /is-equal|is-wrap-compact/);

  const equalHtml = renderToStaticMarkup(React.createElement(SegmentedControl, {
    ariaLabel: '云盘同步方向',
    layout: 'equal',
    wrapOnCompact: true,
    value: 'upload',
    onChange: noop,
    options: [
      { id: 'upload', label: 'NAS → 115 网盘 · 上传' },
      { id: 'download', label: '115 网盘 → NAS · 下载' },
    ],
  }));
  assert.match(equalHtml, /class="hg-segmented is-equal is-wrap-compact"/);
  assert.match(equalHtml, /--hg-segmented-cols:2/);
  assert.match(equalHtml, /role="radiogroup"/);
  assert.match(equalHtml, /role="radio"[^>]*aria-checked="true"/);

  const tabHtml = renderToStaticMarkup(React.createElement(React.Fragment, null,
    React.createElement(SegmentedControl, {
      role: 'tablist',
      idPrefix: 'demo-view',
      ariaLabel: '视图切换',
      value: 'first',
      onChange: noop,
      options: [
        { id: 'first', label: '视图一' },
        { id: 'second', label: '视图二' },
      ],
    }),
    React.createElement(SegmentedTabPanel, { idPrefix: 'demo-view', optionId: 'first' }, '内容一'),
  ));
  assert.match(tabHtml, /role="tablist"/);
  assert.match(tabHtml, new RegExp(`id="${segmentedTabId('demo-view', 'first')}"[^>]*role="tab"[^>]*aria-selected="true"[^>]*aria-controls="${segmentedPanelId('demo-view', 'first')}"`));
  assert.match(tabHtml, new RegExp(`id="${segmentedTabId('demo-view', 'second')}"[^>]*role="tab"[^>]*aria-selected="false"[^>]*aria-controls="${segmentedPanelId('demo-view', 'second')}"`));
  assert.match(tabHtml, new RegExp(`role="tabpanel"[^>]*id="${segmentedPanelId('demo-view', 'first')}"[^>]*aria-labelledby="${segmentedTabId('demo-view', 'first')}"`));

  const loginHtml = renderToStaticMarkup(React.createElement(XiaomiAccountLoginModal, {
    isOpen: true, modalId: 'a11y-login', title: '登录',
    error: '', errorSequence: 0, onClose: noop,
    tabs: [{ id: 'qr', label: '扫码登录' }, { id: 'password', label: '账号密码' }],
    tab: 'qr', onTabChange: noop,
    actions: React.createElement('button', { type: 'button' }, '确认'),
    children: React.createElement('div', null, '二维码区域'),
  }));
  assert.match(loginHtml, /role="tablist"/);
  assert.match(loginHtml, /id="a11y-login-tab-qr"[^>]*role="tab"[^>]*aria-selected="true"[^>]*aria-controls="a11y-login-panel-qr"/);
  assert.match(loginHtml, /id="a11y-login-tab-password"[^>]*role="tab"[^>]*aria-selected="false"[^>]*aria-controls="a11y-login-panel-password"/);
  assert.match(loginHtml, /role="tabpanel"[^>]*id="a11y-login-panel-qr"[^>]*aria-labelledby="a11y-login-tab-qr"/);
  assert.match(loginHtml, /role="tabpanel"[^>]*id="a11y-login-panel-password"[^>]*aria-labelledby="a11y-login-tab-password"[^>]*hidden=""/);
});

test('InteractiveChart exposes horizontal slider role on focusable container and hides decorative SVG', async () => {
  const { InteractiveChart } = await import('../components/InteractiveChart');
  const t0 = 1700000000000;
  const html = renderToStaticMarkup(React.createElement(InteractiveChart, {
    activeMetric: 'cpuPercent',
    onMetricChange: () => {},
    points: [
      { at: t0, cpuPercent: 18.5, memoryPercent: 45, storagePercent: 61, maxTempCelsius: 40, networkBps: 1024, diskIoBps: 2048 },
      { at: t0 + 60_000, cpuPercent: 34.0, memoryPercent: 46, storagePercent: 61, maxTempCelsius: 41, networkBps: 2048, diskIoBps: 4096 },
    ],
  }));
  assert.match(html, /role="radiogroup"[^>]*aria-label="24 小时历史趋势指标切换"/);
  assert.match(html, /role="slider"[^>]*tabindex="0"[^>]*aria-label="24 小时 CPU 使用率 趋势图，共 2 个采样点"[^>]*aria-orientation="horizontal"[^>]*aria-valuemin="1"[^>]*aria-valuemax="2"[^>]*aria-valuenow="2"[^>]*aria-valuetext="第 2 \/ 2 点/);
  assert.match(html, /<svg id="historySvg"[^>]*aria-hidden="true"/);
  assert.doesNotMatch(html, /role="img"/);
});

test('failedItemRecoveryGuidance covers all known backend error codes and fallback', async () => {
  const { failedItemRecoveryGuidance, formatFailedItemRecoveryHint } = await import(
    '../workbenches/micloudbackup/types'
  );
  const knownCodes = [
    'BLOCK_DOWNLOAD_FAILED',
    'BLOCK_HTTP_ERROR',
    'BLOCK_SHA1_MISMATCH',
    'FILE_SHA1_MISMATCH',
    'NETWORK_ERROR',
    'STORAGE_META_FAILED',
    'DOWNLOAD_FAILED',
    'TARGET_NAME_CONFLICT',
    'NOTE_NAME_CONFLICT',
    'TODO_WRITE_FAILED',
    'CONTACT_AVATAR_FAILED',
  ];
  const fallback = failedItemRecoveryGuidance('UNKNOWN_CODE_XYZ');
  assert.ok(fallback.reason.length > 0 && fallback.action.length > 0);
  for (const code of knownCodes) {
    const guidance = failedItemRecoveryGuidance(code);
    assert.ok(guidance.reason.length > 0 && guidance.action.length > 0, `expected guidance for ${code}`);
    assert.notEqual(guidance.reason, fallback.reason, `expected dedicated reason for ${code}`);
    const hint = formatFailedItemRecoveryHint(code);
    assert.match(hint, /^建议操作：/);
    assert.ok(hint.includes(guidance.reason));
    assert.ok(hint.includes(guidance.action));
  }
  assert.equal(
    formatFailedItemRecoveryHint('BLOCK_DOWNLOAD_FAILED'),
    '建议操作：分块下载未完成，请按上方错误详情排查后重试。',
  );
  assert.equal(formatFailedItemRecoveryHint('BLOCK_DOWNLOAD_FAILED').includes('网络超时'), false);
});

test('restoreFailedModalFallbackFocus resolves task card inside ShadowRoot when last failed row disappears and respects other open modals', async () => {
  const { restoreFailedModalFallbackFocus } = await import('../workbenches/micloudbackup/FailedItemsModal');
  const { registerTransientModalLayer } = await import('../components/useModalKeyboardFocus');

  class FakeShadowRoot {
    host: Record<string, unknown>;
    activeElement: unknown = null;
    hasDialog = false;
    constructor(host: Record<string, unknown>) {
      this.host = host;
    }
    querySelector(selector: string) {
      if (selector === '[role="dialog"][aria-modal="true"]' && this.hasDialog) {
        return { role: 'dialog' };
      }
      return null;
    }
  }

  const prevShadowRoot = (globalThis as Record<string, unknown>).ShadowRoot;
  const prevDocument = (globalThis as Record<string, unknown>).document;

  const body = { tagName: 'BODY' };
  const docElement = { tagName: 'HTML' };
  const host = { tagName: 'DIV', id: 'plugin-shadow-host' };
  const shadowRoot = new FakeShadowRoot(host);
  const fakeDoc = {
    body,
    documentElement: docElement,
    activeElement: body as unknown,
    querySelector: () => null, // Global document cannot see inside ShadowRoot
  };

  (globalThis as Record<string, unknown>).ShadowRoot = FakeShadowRoot;
  (globalThis as Record<string, unknown>).document = fakeDoc;

  try {
    let runBtnFocused = 0;
    const runBtn = {
      id: 'mcb-run-task-task_demo_1',
      isConnected: true,
      ownerDocument: fakeDoc,
      getRootNode: () => shadowRoot,
      focus: () => {
        runBtnFocused += 1;
        shadowRoot.activeElement = runBtn;
        fakeDoc.activeElement = host;
      },
    };
    const card = {
      querySelector: (selector: string) => {
        // Last failed item disappeared -> #mcb-failed-btn-task_demo_1 is gone
        if (selector === '#mcb-failed-btn-task_demo_1:not(:disabled)') return null;
        if (selector === '#mcb-run-task-task_demo_1:not(:disabled)') return runBtn;
        return null;
      },
    };
    const scope = {
      getRootNode: () => shadowRoot,
      querySelector: (selector: string) =>
        selector === '[data-testid="mcb-task-card-task_demo_1"]' ? card : null,
    } as unknown as HTMLElement;

    // 1. Last failed item disappears in ShadowRoot and focus dropped to BODY -> restores to #mcb-run-task-task_demo_1
    shadowRoot.activeElement = null;
    fakeDoc.activeElement = body;
    assert.equal(restoreFailedModalFallbackFocus(scope, 'task_demo_1'), true);
    assert.equal(runBtnFocused, 1);
    assert.equal(shadowRoot.activeElement, runBtn);

    // 2. Focus dropped to ShadowRoot host -> also restores to #mcb-run-task-task_demo_1
    shadowRoot.activeElement = host;
    fakeDoc.activeElement = host;
    assert.equal(restoreFailedModalFallbackFocus(scope, 'task_demo_1'), true);
    assert.equal(runBtnFocused, 2);

    // 3. Another modal opened inside the same ShadowRoot before delayed refresh settles -> must NOT steal focus
    const otherModalInput = { id: 'verify-modal-close-btn' };
    shadowRoot.hasDialog = true;
    shadowRoot.activeElement = otherModalInput;
    assert.equal(restoreFailedModalFallbackFocus(scope, 'task_demo_1'), false);
    assert.equal(runBtnFocused, 2);
    assert.equal(shadowRoot.activeElement, otherModalInput);
    shadowRoot.hasDialog = false;

    // 4. Another transient modal registered in stack -> must NOT steal focus even if focus is temporarily on body
    shadowRoot.activeElement = null;
    fakeDoc.activeElement = body;
    const unregister = registerTransientModalLayer('mcb-verify-modal');
    try {
      assert.equal(restoreFailedModalFallbackFocus(scope, 'task_demo_1'), false);
      assert.equal(runBtnFocused, 2);
    } finally {
      unregister();
    }

    // 5. User already moved focus to another control inside ShadowRoot -> focusIfLost preserves user focus
    const otherCardButton = { id: 'mcb-run-task-task_demo_2' };
    shadowRoot.activeElement = otherCardButton;
    fakeDoc.activeElement = host;
    assert.equal(restoreFailedModalFallbackFocus(scope, 'task_demo_1'), true);
    assert.equal(runBtnFocused, 2);
    assert.equal(shadowRoot.activeElement, otherCardButton);
  } finally {
    if (prevShadowRoot === undefined) {
      delete (globalThis as Record<string, unknown>).ShadowRoot;
    } else {
      (globalThis as Record<string, unknown>).ShadowRoot = prevShadowRoot;
    }
    if (prevDocument === undefined) {
      delete (globalThis as Record<string, unknown>).document;
    } else {
      (globalThis as Record<string, unknown>).document = prevDocument;
    }
  }
});

test('restoreFailedModalFallbackFocus restores Runs origin button or same-row locate button when task card is unmounted', async () => {
  const { restoreFailedModalFallbackFocus } = await import('../workbenches/micloudbackup/FailedItemsModal');
  const { registerTransientModalLayer } = await import('../components/useModalKeyboardFocus');

  class FakeShadowRoot {
    host: Record<string, unknown>;
    activeElement: unknown = null;
    hasDialog = false;
    constructor(host: Record<string, unknown>) {
      this.host = host;
    }
    querySelector(selector: string) {
      return this.hasDialog && selector === '[role="dialog"][aria-modal="true"]' ? { role: 'dialog' } : null;
    }
  }

  const prevShadowRoot = (globalThis as Record<string, unknown>).ShadowRoot;
  const prevDocument = (globalThis as Record<string, unknown>).document;
  (globalThis as Record<string, unknown>).ShadowRoot = FakeShadowRoot;

  try {
    const body = { tagName: 'BODY' };
    const host = { tagName: 'MCB-HOST' };
    const fakeDoc: {
      body: typeof body;
      documentElement: Record<string, unknown>;
      activeElement: unknown;
      querySelector: (selector: string) => unknown;
    } = {
      body,
      documentElement: { tagName: 'HTML' },
      activeElement: body,
      querySelector: () => null,
    };
    (globalThis as Record<string, unknown>).document = fakeDoc;

    const shadowRoot = new FakeShadowRoot(host);
    let verifyOriginFocused = 0;
    let locateBtnFocused = 0;
    const verifyOriginBtn = {
      isConnected: true,
      ownerDocument: fakeDoc,
      getRootNode: () => shadowRoot,
      focus: () => {
        verifyOriginFocused += 1;
        shadowRoot.activeElement = verifyOriginBtn;
        fakeDoc.activeElement = host;
      },
    };
    const locateBtn = {
      isConnected: true,
      ownerDocument: fakeDoc,
      getRootNode: () => shadowRoot,
      focus: () => {
        locateBtnFocused += 1;
        shadowRoot.activeElement = locateBtn;
        fakeDoc.activeElement = host;
      },
    };

    let originMounted = true;
    const scope = {
      getRootNode: () => shadowRoot,
      querySelector: (selector: string) => {
        if (originMounted && selector === '#mcb-run-verify-btn-run_demo_2:not(:disabled)') {
          return verifyOriginBtn;
        }
        if (selector === '[data-testid="mcb-run-locate-btn-run_demo_2"]:not(:disabled)') {
          return locateBtn;
        }
        if (selector === '[data-testid="mcb-run-locate-btn-run_demo_1"]:not(:disabled)') {
          return locateBtn;
        }
        return null;
      },
    } as unknown as HTMLElement;

    // 1. Runs -> Verify -> Failed -> Close while origin verify button is still mounted -> focuses origin button
    shadowRoot.activeElement = null;
    fakeDoc.activeElement = body;
    assert.equal(
      restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
        runId: 'run_demo_2',
        triggerElementId: 'mcb-run-verify-btn-run_demo_2',
      }),
      true,
    );
    assert.equal(verifyOriginFocused, 1);
    assert.equal(locateBtnFocused, 0);
    assert.equal(shadowRoot.activeElement, verifyOriginBtn);

    // 2. Runs -> Failed -> Confirm Clear unmounts #mcb-run-failed-btn-run_demo_1 -> falls back to same-row locate button
    originMounted = false;
    shadowRoot.activeElement = host;
    fakeDoc.activeElement = host;
    assert.equal(
      restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
        runId: 'run_demo_1',
        triggerElementId: 'mcb-run-failed-btn-run_demo_1',
      }),
      true,
    );
    assert.equal(locateBtnFocused, 1);
    assert.equal(shadowRoot.activeElement, locateBtn);

    // 3. Another modal opened before refresh settles -> must NOT steal focus
    shadowRoot.activeElement = null;
    fakeDoc.activeElement = body;
    const unregister = registerTransientModalLayer('mcb-verify-modal');
    try {
      assert.equal(
        restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
          runId: 'run_demo_1',
          triggerElementId: 'mcb-run-failed-btn-run_demo_1',
        }),
        false,
      );
      assert.equal(locateBtnFocused, 1);
    } finally {
      unregister();
    }

    // 4. User already focused another control -> focusIfLost preserves user focus
    const userFocusedBtn = { id: 'mcb-run-locate-btn-run_demo_3' };
    shadowRoot.activeElement = userFocusedBtn;
    fakeDoc.activeElement = host;
    assert.equal(
      restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
        runId: 'run_demo_1',
        triggerElementId: 'mcb-run-failed-btn-run_demo_1',
      }),
      true,
    );
    assert.equal(locateBtnFocused, 1);
    assert.equal(shadowRoot.activeElement, userFocusedBtn);
  } finally {
    if (prevShadowRoot === undefined) {
      delete (globalThis as Record<string, unknown>).ShadowRoot;
    } else {
      (globalThis as Record<string, unknown>).ShadowRoot = prevShadowRoot;
    }
    if (prevDocument === undefined) {
      delete (globalThis as Record<string, unknown>).document;
    } else {
      (globalThis as Record<string, unknown>).document = prevDocument;
    }
  }
});

test('FailedItemsModal renders disabled danger-subtle clear and primary retry buttons during initial loading state', async () => {
  const { FailedItemsModal } = await import('../workbenches/micloudbackup/FailedItemsModal');
  const html = renderToStaticMarkup(
    React.createElement(FailedItemsModal, {
      task: {
        id: 'task_demo_1',
        name: '主力相册每日备份',
        accountId: 'mi_demo_main',
        accountLabel: '主力小米账号（演示）',
        taskType: 'gallery',
        targetDir: '/nas/pool0/u10001/data/小米云相册',
        selectedAlbumIds: ['1'],
        selectedSharedAlbumIds: [],
        includePrivateAlbum: false,
        privateParentPath: '',
        privateFolderName: '',
        privateHideDot: true,
        privateEffectivePath: '',
        dirPreset: 'album_flat',
        mediaFilter: 'all',
        xmpSidecar: false,
        schedule: 'daily',
        dailyTime: '03:00',
        speedLimitKBps: 0,
        exifBackfillJpeg: false,
        realtimeEnabled: false,
        enabled: true,
        syncedCount: 1520,
        failedCount: 1,
        lastRunAt: 0,
        lastRunStatus: 'partial',
        lastRunMessage: '备份完成（部分失败）：新增 12，跳过 1508，失败 1',
        runtimeState: 'idle',
        progress: null,
      },
      onClose: () => {},
      onSubmitted: () => {},
    }),
  );
  assert.match(html, /正在加载失败文件/);
  assert.match(html, /class="hg-btn hg-btn-danger-subtle"[^>]*disabled=""[^>]*data-testid="mcb-clear-failed-btn"/);
  assert.match(html, /class="hg-btn hg-btn-primary"[^>]*disabled=""[^>]*data-testid="mcb-retry-failed-btn"/);
  assert.doesNotMatch(html, /mcb-clear-failed-confirm/);
});

test('VerifyModal renders semantic desktop table headers, file-specific checkbox labels, and mobile cards in DOM order', () => {
  const sampleTask = {
    id: 'task_verify_a11y',
    name: '相册校验测试',
    accountId: 'mi_demo_main',
    accountLabel: '测试账号',
    taskType: 'gallery' as const,
    targetDir: '/nas/pool0/u10001/data/photos',
    selectedAlbumIds: ['1'],
    selectedSharedAlbumIds: [],
    includePrivateAlbum: false,
    privateParentPath: '',
    privateFolderName: '',
    privateHideDot: true,
    privateEffectivePath: '',
    dirPreset: 'album_flat' as const,
    mediaFilter: 'all' as const,
    xmpSidecar: false,
    schedule: 'daily' as const,
    dailyTime: '03:00',
    speedLimitKBps: 0,
    exifBackfillJpeg: false,
    realtimeEnabled: false,
    enabled: true,
    syncedCount: 100,
    failedCount: 0,
    lastRunAt: 0,
    lastRunStatus: 'succeeded',
    lastRunMessage: '完成',
    runtimeState: 'idle' as const,
    progress: null,
  };
  const sampleReport = {
    taskId: sampleTask.id,
    mode: 'quick' as const,
    status: 'succeeded',
    checkedAt: 1700000500,
    totalChecked: 10,
    okCount: 6,
    missingCount: 1,
    mismatchCount: 2,
    suspectedCorruptedCount: 1,
    unreadableCount: 1,
    truncated: false,
    items: [
      {
        itemId: 'item_missing',
        albumId: '1',
        isShared: false,
        fileName: 'IMG_missing.jpg',
        relPath: 'Camera/IMG_missing.jpg',
        logicalPath: '/Camera/IMG_missing.jpg',
        status: 'missing' as const,
        expectedSize: 2048,
        actualSize: null,
        suspectedCorrupted: false,
        defaultAction: 'redownload' as const,
      },
      {
        itemId: 'item_deleted',
        albumId: '1',
        isShared: false,
        fileName: 'IMG_deleted.jpg',
        relPath: 'Camera/IMG_deleted.jpg',
        logicalPath: '/Camera/IMG_deleted.jpg',
        status: 'missing' as const,
        expectedSize: 4096,
        actualSize: null,
        suspectedCorrupted: false,
        cloudDeleted: true,
        defaultAction: 'skip' as const,
      },
      {
        itemId: 'item_mismatch',
        albumId: '1',
        isShared: false,
        fileName: 'IMG_mismatch.jpg',
        relPath: 'Camera/IMG_mismatch.jpg',
        logicalPath: '/Camera/IMG_mismatch.jpg',
        status: 'size_mismatch' as const,
        expectedSize: 8192,
        actualSize: 1024,
        suspectedCorrupted: true,
        defaultAction: 'overwrite' as const,
      },
      {
        itemId: 'item_unreadable',
        albumId: '1',
        isShared: false,
        fileName: 'IMG_locked.jpg',
        relPath: 'Camera/IMG_locked.jpg',
        logicalPath: '/Camera/IMG_locked.jpg',
        status: 'unreadable' as const,
        expectedSize: 512,
        actualSize: 512,
        suspectedCorrupted: false,
        defaultAction: 'skip' as const,
      },
    ],
  };

  const renderModal = () =>
    renderToStaticMarkup(
      React.createElement(VerifyModal, {
        task: sampleTask,
        initialReport: sampleReport,
        onClose: () => {},
        onActionSubmitted: () => {},
      }),
    );

  const prevWindow = (globalThis as Record<string, unknown>).window;
  try {
    // 1. Desktop fallback when window.matchMedia is absent
    delete (globalThis as Record<string, unknown>).window;
    const desktopHtml = renderModal();
    assert.match(desktopHtml, /<table class="mcb-table mcb-verify-table" data-testid="mcb-verify-table">/);
    assert.match(desktopHtml, /<thead>/);
    assert.match(desktopHtml, /<th scope="row" class="mcb-verify-col-file">/);
    assert.doesNotMatch(desktopHtml, /<td class="mcb-verify-col-file">/);
    assert.doesNotMatch(desktopHtml, /<ul class="mcb-verify-list"/);
    assert.match(desktopHtml, /aria-label="补拉「IMG_missing\.jpg」"/);
    assert.match(desktopHtml, /aria-label="移除「IMG_deleted\.jpg」记录"/);
    assert.match(desktopHtml, /data-testid="mcb-verify-row-item_missing"/);
    assert.match(desktopHtml, /data-testid="mcb-verify-guidance-item_missing"/);

    const unreadableRowMatch = desktopHtml.match(
      /<tr data-testid="mcb-verify-row-item_unreadable">([\s\S]*?)<\/tr>/,
    );
    assert.ok(unreadableRowMatch, 'expected unreadable table row');
    assert.match(unreadableRowMatch[1], /不可处理/);
    assert.doesNotMatch(unreadableRowMatch[1], /<input|<button/);

    // 2. Mobile card list when matchMedia('(max-width: 640px)') matches
    (globalThis as Record<string, unknown>).window = {
      matchMedia: (query: string) => ({
        matches: query === '(max-width: 640px)',
        media: query,
        addEventListener: () => {},
        removeEventListener: () => {},
      }),
    };
    const mobileHtml = renderModal();
    assert.match(
      mobileHtml,
      /<ul class="mcb-verify-list" aria-label="备份文件校验结果" data-testid="mcb-verify-table">/,
    );
    assert.doesNotMatch(mobileHtml, /<table class="mcb-table mcb-verify-table"/);
    assert.match(mobileHtml, /aria-label="补拉「IMG_missing\.jpg」"/);
    assert.match(mobileHtml, /aria-label="移除「IMG_deleted\.jpg」记录"/);

    const missingCardMatch = mobileHtml.match(
      /<li class="mcb-verify-card" data-testid="mcb-verify-row-item_missing">([\s\S]*?)<\/li>/,
    );
    assert.ok(missingCardMatch, 'expected mobile card for missing item');
    const cardBody = missingCardMatch[1];
    const fileIdx = cardBody.indexOf('mcb-verify-card-file');
    const statusIdx = cardBody.indexOf('mcb-verify-card-status');
    const sizesIdx = cardBody.indexOf('<dl class="mcb-verify-card-sizes">');
    const actionIdx = cardBody.indexOf('mcb-verify-card-action');
    assert.ok(fileIdx >= 0 && statusIdx > fileIdx && sizesIdx > statusIdx && actionIdx > sizesIdx);
    assert.match(cardBody, /<dt>本地大小<\/dt>/);
    assert.match(cardBody, /<dt>云端大小<\/dt>/);
    assert.match(cardBody, /data-testid="mcb-verify-guidance-item_missing"/);

    const unreadableCardMatch = mobileHtml.match(
      /<li class="mcb-verify-card" data-testid="mcb-verify-row-item_unreadable">([\s\S]*?)<\/li>/,
    );
    assert.ok(unreadableCardMatch, 'expected mobile card for unreadable item');
    assert.match(unreadableCardMatch[1], /不可处理/);
    assert.doesNotMatch(unreadableCardMatch[1], /<input|<button/);
  } finally {
    if (prevWindow === undefined) {
      delete (globalThis as Record<string, unknown>).window;
    } else {
      (globalThis as Record<string, unknown>).window = prevWindow;
    }
  }
});

test('FailedItemsModal renders h3 section headings and links per-item conflict errors via aria-invalid and aria-describedby', async () => {
  const { FailedItemsModal } = await import('../workbenches/micloudbackup/FailedItemsModal');
  const task = {
    id: 'task_demo_1',
    name: '主力相册每日备份',
    accountId: 'mi_demo_main',
    accountLabel: '主力小米账号（演示）',
    taskType: 'gallery' as const,
    targetDir: '/nas/pool0/u10001/data/小米云相册',
    selectedAlbumIds: ['1'],
    selectedSharedAlbumIds: [],
    includePrivateAlbum: false,
    privateParentPath: '',
    privateFolderName: '',
    privateHideDot: true,
    privateEffectivePath: '',
    dirPreset: 'album_flat' as const,
    mediaFilter: 'all' as const,
    xmpSidecar: false,
    schedule: 'daily' as const,
    dailyTime: '03:00',
    speedLimitKBps: 0,
    exifBackfillJpeg: false,
    realtimeEnabled: false,
    enabled: true,
    syncedCount: 1520,
    failedCount: 3,
    lastRunAt: 0,
    lastRunStatus: 'partial',
    lastRunMessage: '备份完成（部分失败）',
    runtimeState: 'idle' as const,
    progress: null,
  };
  const snapshot = {
    items: [
      {
        itemId: 'conflict item with spaces',
        albumId: '1',
        isShared: false,
        fileName: 'dir_clash.jpg',
        relPath: '旅行/dir_clash.jpg',
        errorCode: 'REBUILD_TYPE_CONFLICT',
        errorMessage: '本地目录与云端文件同名',
        attempts: 1,
        updatedAt: 1700000000,
        isRebuildConflict: true,
        allowedDecisions: ['keep_local' as const],
      },
      {
        itemId: 'conflict_supported',
        albumId: '1',
        isShared: false,
        fileName: 'diff.jpg',
        relPath: '旅行/diff.jpg',
        errorCode: 'REBUILD_CONFLICT',
        errorMessage: '本地与云端摘要不同',
        attempts: 1,
        updatedAt: 1700000000,
        isRebuildConflict: true,
        allowedDecisions: ['keep_cloud' as const, 'keep_local' as const, 'keep_both' as const],
      },
      {
        itemId: 'ordinary_1',
        albumId: '1',
        isShared: false,
        fileName: 'timeout.jpg',
        relPath: '旅行/timeout.jpg',
        errorCode: 'NETWORK_TIMEOUT',
        errorMessage: '下载超时',
        attempts: 2,
        updatedAt: 1700000000,
      },
    ],
    conflictCount: 2,
    ordinaryCount: 1,
  };

  // 1. Bulk action unsupported on first conflict item -> h3 headings + linked aria-invalid/aria-describedby
  const invalidHtml = renderToStaticMarkup(
    React.createElement(FailedItemsModal, {
      task,
      initialSnapshot: snapshot,
      initialDefaultAction: 'keep_cloud',
      onClose: () => {},
      onSubmitted: () => {},
    }),
  );
  assert.match(invalidHtml, /<h3 class="mcb-section-heading">重建冲突项（2）<\/h3>/);
  assert.match(invalidHtml, /<h3 class="mcb-section-heading">普通同步失败项（1）<\/h3>/);

  const invalidTriggerMatch = invalidHtml.match(
    /<button[^>]*data-testid="mcb-rebuild-choice-conflict item with spaces-trigger"[^>]*>/,
  );
  assert.ok(invalidTriggerMatch, 'Expected trigger button for unsupported conflict item');
  assert.match(invalidTriggerMatch[0], /aria-invalid="true"/);
  const describedByMatch = invalidTriggerMatch[0].match(/aria-describedby="([^"]+)"/);
  assert.ok(describedByMatch, 'Expected aria-describedby on unsupported conflict trigger');
  const errorId = describedByMatch[1];
  assert.doesNotMatch(errorId, /\s/, 'Error ID must not contain whitespace');
  assert.ok(
    invalidHtml.includes(`<p id="${errorId}" class="mcb-field-error">此项不支持当前批量选择，请指定单项处理方式。</p>`),
    `Expected matching error paragraph with id="${errorId}"`,
  );

  // Supported conflict item omits aria-invalid and aria-describedby
  const supportedTriggerMatch = invalidHtml.match(
    /<button[^>]*data-testid="mcb-rebuild-choice-conflict_supported-trigger"[^>]*>/,
  );
  assert.ok(supportedTriggerMatch, 'Expected trigger button for supported conflict item');
  assert.doesNotMatch(supportedTriggerMatch[0], /aria-invalid=/);
  assert.doesNotMatch(supportedTriggerMatch[0], /aria-describedby=/);

  // 2. Choosing an allowed override removes aria-invalid, aria-describedby, and the per-item error
  const resolvedHtml = renderToStaticMarkup(
    React.createElement(FailedItemsModal, {
      task,
      initialSnapshot: snapshot,
      initialDefaultAction: 'keep_cloud',
      initialOverrides: new Map([['conflict item with spaces', 'keep_local' as const]]),
      onClose: () => {},
      onSubmitted: () => {},
    }),
  );
  const resolvedTriggerMatch = resolvedHtml.match(
    /<button[^>]*data-testid="mcb-rebuild-choice-conflict item with spaces-trigger"[^>]*>/,
  );
  assert.ok(resolvedTriggerMatch, 'Expected trigger button after choosing allowed override');
  assert.doesNotMatch(resolvedTriggerMatch[0], /aria-invalid=/);
  assert.doesNotMatch(resolvedTriggerMatch[0], /aria-describedby=/);
  assert.doesNotMatch(resolvedHtml, /此项不支持当前批量选择，请指定单项处理方式。/);
});

test('VerifyModal renders 返回原任务 footer button before 关闭 only when onLocateTask is provided', async () => {
  const { VerifyModal } = await import('../workbenches/micloudbackup/VerifyModal');
  const sampleTask = {
    id: 'task_demo_1',
    name: '主力相册每日备份',
    accountId: 'mi_demo_main',
    accountLabel: '主力小米账号（演示）',
    taskType: 'gallery' as const,
    targetDir: '/nas/pool0/u10001/data/小米云相册',
    selectedAlbumIds: ['1'],
    selectedSharedAlbumIds: [],
    includePrivateAlbum: false,
    privateParentPath: '',
    privateFolderName: '',
    privateHideDot: true,
    privateEffectivePath: '',
    dirPreset: 'album_flat' as const,
    mediaFilter: 'all' as const,
    xmpSidecar: false,
    schedule: 'daily' as const,
    dailyTime: '03:00',
    speedLimitKBps: 0,
    exifBackfillJpeg: false,
    realtimeEnabled: false,
    enabled: true,
    syncedCount: 1520,
    failedCount: 1,
    lastRunAt: 0,
    lastRunStatus: 'partial' as const,
    lastRunMessage: '校验完成（存在异常）',
    runtimeState: 'idle' as const,
    progress: null,
  };

  const withLocateHtml = renderToStaticMarkup(
    React.createElement(VerifyModal, {
      task: sampleTask,
      triggerElementId: 'mcb-run-verify-btn-run_demo_4',
      onClose: () => {},
      onLocateTask: () => {},
      onActionSubmitted: () => {},
    }),
  );
  assert.match(
    withLocateHtml,
    /<button type="button" class="hg-btn" data-testid="mcb-verify-locate-task-btn">返回原任务<\/button>/,
  );
  const locateIdx = withLocateHtml.indexOf('data-testid="mcb-verify-locate-task-btn"');
  const closeIdx = withLocateHtml.indexOf('>关闭</button>');
  const submitIdx = withLocateHtml.indexOf('data-testid="mcb-repair-submit-btn"');
  assert.ok(locateIdx > -1 && closeIdx > locateIdx && submitIdx > closeIdx);

  const withoutLocateHtml = renderToStaticMarkup(
    React.createElement(VerifyModal, {
      task: sampleTask,
      onClose: () => {},
      onActionSubmitted: () => {},
    }),
  );
  assert.doesNotMatch(withoutLocateHtml, /mcb-verify-locate-task-btn/);
  assert.doesNotMatch(withoutLocateHtml, /返回原任务/);
});

test('restoreFailedModalFallbackFocus falls back to same-row locate button when VerifyModal trigger unmounts after full repair', async () => {
  const { restoreFailedModalFallbackFocus } = await import('../workbenches/micloudbackup/FailedItemsModal');

  const prevDocument = (globalThis as Record<string, unknown>).document;
  try {
    const body = { tagName: 'BODY' };
    const fakeDoc = {
      body,
      documentElement: { tagName: 'HTML' },
      activeElement: body as unknown,
      querySelector: () => null,
    };
    (globalThis as Record<string, unknown>).document = fakeDoc;

    let locateFocused = 0;
    const locateBtn = {
      id: 'mcb-run-locate-btn-run_demo_4',
      isConnected: true,
      ownerDocument: fakeDoc,
      getRootNode: () => fakeDoc,
      focus: () => {
        locateFocused += 1;
        fakeDoc.activeElement = locateBtn;
      },
    };
    const scope = {
      getRootNode: () => fakeDoc,
      querySelector: (selector: string) => {
        if (selector === '[data-testid="mcb-run-locate-btn-run_demo_4"]:not(:disabled)') {
          return locateBtn;
        }
        return null;
      },
    } as unknown as HTMLElement;

    assert.equal(
      restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
        runId: 'run_demo_4',
        triggerElementId: 'mcb-run-verify-btn-run_demo_4',
      }),
      true,
    );
    assert.equal(locateFocused, 1);
    assert.equal(fakeDoc.activeElement, locateBtn);
  } finally {
    if (prevDocument === undefined) {
      delete (globalThis as Record<string, unknown>).document;
    } else {
      (globalThis as Record<string, unknown>).document = prevDocument;
    }
  }
});

test('resolveVerifyModalTriggerElementId prefers stable locate button after runs-sourced submit so delayed refresh unmount keeps focus off BODY', async () => {
  const { resolveVerifyModalTriggerElementId } = await import('../workbenches/micloudbackup/runRecovery');
  const { restoreFailedModalFallbackFocus } = await import('../workbenches/micloudbackup/FailedItemsModal');

  assert.equal(resolveVerifyModalTriggerElementId(null, false), undefined);
  assert.equal(resolveVerifyModalTriggerElementId(null, true), undefined);
  assert.equal(
    resolveVerifyModalTriggerElementId('run_demo_4', false),
    'mcb-run-verify-btn-run_demo_4',
  );
  assert.equal(
    resolveVerifyModalTriggerElementId('run_demo_4', true),
    'mcb-run-locate-btn-run_demo_4',
  );

  const prevDocument = (globalThis as Record<string, unknown>).document;
  try {
    const body = { tagName: 'BODY' };
    const fakeDoc = {
      body,
      documentElement: { tagName: 'HTML' },
      activeElement: body as unknown,
      querySelector: () => null,
    };
    (globalThis as Record<string, unknown>).document = fakeDoc;

    let verifyMounted = true;
    const verifyBtn = {
      id: 'mcb-run-verify-btn-run_demo_4',
      get isConnected() {
        return verifyMounted;
      },
      ownerDocument: fakeDoc,
      getRootNode: () => fakeDoc,
      focus: () => {
        fakeDoc.activeElement = verifyBtn;
      },
    };
    const locateBtn = {
      id: 'mcb-run-locate-btn-run_demo_4',
      isConnected: true,
      ownerDocument: fakeDoc,
      getRootNode: () => fakeDoc,
      focus: () => {
        fakeDoc.activeElement = locateBtn;
      },
    };
    const otherBtn = {
      id: 'mcb-refresh-btn',
      isConnected: true,
      ownerDocument: fakeDoc,
      getRootNode: () => fakeDoc,
      focus: () => {
        fakeDoc.activeElement = otherBtn;
      },
    };
    const scope = {
      getRootNode: () => fakeDoc,
      querySelector: (selector: string) => {
        if (selector === '#mcb-run-verify-btn-run_demo_4:not(:disabled)') {
          return verifyMounted ? verifyBtn : null;
        }
        if (
          selector === '#mcb-run-locate-btn-run_demo_4:not(:disabled)' ||
          selector === '[data-testid="mcb-run-locate-btn-run_demo_4"]:not(:disabled)'
        ) {
          return locateBtn;
        }
        return null;
      },
    } as unknown as HTMLElement;

    // Closing without submitting restores to the original verify button while it is still mounted.
    assert.equal(
      restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
        runId: 'run_demo_4',
        triggerElementId: resolveVerifyModalTriggerElementId('run_demo_4', false),
      }),
      true,
    );
    assert.equal(fakeDoc.activeElement, verifyBtn);

    // Closing after submitting repair while refreshState(true) is still in-flight (verifyBtn still mounted)
    // lands directly on the stable locate button, so delayed refresh unmounting verifyBtn never drops focus to BODY.
    fakeDoc.activeElement = body;
    assert.equal(
      restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
        runId: 'run_demo_4',
        triggerElementId: resolveVerifyModalTriggerElementId('run_demo_4', true),
      }),
      true,
    );
    assert.equal(fakeDoc.activeElement, locateBtn);

    // Simulate delayed refreshState(true) completing and unmounting verifyBtn.
    verifyMounted = false;
    if (fakeDoc.activeElement === verifyBtn) {
      fakeDoc.activeElement = body;
    }
    assert.equal(fakeDoc.activeElement, locateBtn);

    // If the user actively moved focus elsewhere, fallback recovery does not steal focus.
    fakeDoc.activeElement = otherBtn;
    restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
      runId: 'run_demo_4',
      triggerElementId: resolveVerifyModalTriggerElementId('run_demo_4', true),
    });
    assert.equal(fakeDoc.activeElement, otherBtn);
  } finally {
    if (prevDocument === undefined) {
      delete (globalThis as Record<string, unknown>).document;
    } else {
      (globalThis as Record<string, unknown>).document = prevDocument;
    }
  }
});

test('shouldMarkVerifySessionSubmitted isolates late submit callback from a closed modal session', async () => {
  const {
    resolveVerifyModalTriggerElementId,
    shouldMarkVerifySessionSubmitted,
  } = await import('../workbenches/micloudbackup/runRecovery');

  let activeSession: { sessionId: number; sourceRunId: string | null } = {
    sessionId: 0,
    sourceRunId: null,
  };
  let actionSubmitted = false;

  const openRunModal = (runId: string) => {
    const nextSessionId = activeSession.sessionId + 1;
    activeSession = { sessionId: nextSessionId, sourceRunId: runId };
    actionSubmitted = false;
    const capturedSession = { ...activeSession };
    return {
      onActionSubmitted: () => {
        if (shouldMarkVerifySessionSubmitted(activeSession, capturedSession)) {
          actionSubmitted = true;
        }
      },
      onClose: () => {
        const triggerId = resolveVerifyModalTriggerElementId(
          activeSession.sourceRunId,
          actionSubmitted,
        );
        activeSession = { sessionId: activeSession.sessionId + 1, sourceRunId: null };
        actionSubmitted = false;
        return triggerId;
      },
    };
  };

  // Open r3, start a request (capturing r3 callback), close r3, and open r4.
  const r3Modal = openRunModal('run_demo_3');
  assert.equal(r3Modal.onClose(), 'mcb-run-verify-btn-run_demo_3');

  const r4Modal = openRunModal('run_demo_4');
  // Late r3 callback arrives while r4 is open; must NOT mark r4 as submitted.
  r3Modal.onActionSubmitted();
  assert.equal(actionSubmitted, false);
  assert.equal(r4Modal.onClose(), 'mcb-run-verify-btn-run_demo_4');

  // Reopening the same run (r3) gets a new sessionId; the stale first r3 callback still cannot mutate it.
  const r3Reopened = openRunModal('run_demo_3');
  r3Modal.onActionSubmitted();
  assert.equal(actionSubmitted, false);
  // Submitting within the active r3 session DOES mark it submitted and targets the locate button.
  r3Reopened.onActionSubmitted();
  assert.equal(actionSubmitted, true);
  assert.equal(r3Reopened.onClose(), 'mcb-run-locate-btn-run_demo_3');
});

test('CloudSync filter parsing, byte formatting, and task rule summary helpers', () => {
  assert.deepEqual(
    parseCloudSyncRuleList('*.tmp\n.DS_Store, @eaDir/**，*.tmp\n  '),
    ['*.tmp', '.DS_Store', '@eaDir/**'],
  );
  assert.deepEqual(
    normalizeCloudSyncExtensions('tmp, .LOG, *.part, .tmp'),
    ['.tmp', '.log', '.part'],
  );
  assert.equal(formatCloudSyncBytes(0), '0 B');
  assert.equal(formatCloudSyncBytes(512), '512 B');
  assert.equal(formatCloudSyncBytes(1536), '1.5 KB');
  assert.equal(formatCloudSyncBytes(5 * 1024 * 1024), '5.0 MB');
  assert.equal(formatCloudSyncBytes(2 * 1024 * 1024 * 1024), '2.00 GB');

  const chips = formatCloudSyncTaskRuleSummary({
    id: 't1',
    accountId: 'a1',
    name: 'Bidirectional Photos',
    direction: 'bidirectional',
    nasPath: '/nas/pool0/u10001/data/Photos',
    cloudPath: '/Photos',
    schedule: '6h',
    percent: 100,
    serverConfirmedCompleted: true,
    status: 'completed',
    lastRunText: 'ok',
    conflictPolicy: 'prefer_local',
    filters: {
      excludeGlobs: ['.DS_Store'],
      excludeExtensions: ['.tmp', '.part'],
      maxFileSizeBytes: 500 * 1024 * 1024,
    },
    uploadLimitKbps: 1024,
    downloadLimitKbps: 2048,
  });
  assert.deepEqual(chips, [
    '双向 · 本地优先',
    '排除 3 项',
    '单文件 ≤ 500.0 MB',
    '限速 ↑1024 / ↓2048 KB/s',
  ]);
});

test('CloudSync cross-layer history contract: real Python get_task_history() 21 entries -> frontend parser & timestamp formatter', async () => {
  const { execFileSync } = await import('node:child_process');
  const { formatCloudSyncHistoryTimestamp, normalizeCloudSyncTaskHistoryPayload } = await import('./pluginWorkbenches');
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

test('download batch URI parser, search, sort, and speed schedule helpers', () => {
  const parsed = parseBatchDownloadUris('  https://example.org/a.iso \r\n\n magnet:?xt=urn:btih:abc \n   ');
  assert.deepEqual(parsed, ['https://example.org/a.iso', 'magnet:?xt=urn:btih:abc']);

  const sampleTasks = [
    {
      id: 't1',
      name: 'Ubuntu 24.04 ARM64',
      sourceUri: 'magnet:?xt=urn:btih:1111',
      sizeText: '2.5 GiB',
      downloadSpeedText: '10 MiB/s',
      uploadSpeedText: '1 MiB/s',
      etaText: '1m',
      percent: 40,
      serverConfirmedCompleted: false,
      status: 'transferring' as const,
      category: 'downloading' as const,
      savePath: '/nas/pool0/u10001/data/Downloads/ISOs',
      peersText: '10',
    },
    {
      id: 't2',
      name: 'Alpine Linux',
      sourceUri: 'https://alpinelinux.org/alpine.iso',
      sizeText: '512 MiB',
      downloadSpeedText: '0 B/s',
      uploadSpeedText: '0 B/s',
      etaText: '已完成',
      percent: 100,
      serverConfirmedCompleted: true,
      status: 'completed' as const,
      category: 'completed' as const,
      savePath: '/nas/pool0/u10001/data/Downloads',
      peersText: '0',
    },
    {
      id: 't3',
      name: 'Debian Bookworm',
      sourceUri: 'https://debian.org/debian.iso',
      sizeText: '1.2 GiB',
      totalBytes: 1288490189,
      downloadSpeedText: '0 B/s',
      uploadSpeedText: '0 B/s',
      etaText: '已暂停',
      percent: 75,
      serverConfirmedCompleted: false,
      status: 'paused' as const,
      category: 'stopped' as const,
      savePath: '/nas/pool0/u10001/data/Media',
      peersText: '0',
    },
  ];

  // Search by name, URI, and savePath
  assert.deepEqual(searchDownloadTasks(sampleTasks, 'alpine').map((t) => t.id), ['t2']);
  assert.deepEqual(searchDownloadTasks(sampleTasks, 'btih:1111').map((t) => t.id), ['t1']);
  assert.deepEqual(searchDownloadTasks(sampleTasks, 'media').map((t) => t.id), ['t3']);

  // Sort by name, progress, size, status
  assert.deepEqual(sortDownloadTasks(sampleTasks, 'name', 'asc').map((t) => t.id), ['t2', 't3', 't1']);
  assert.deepEqual(sortDownloadTasks(sampleTasks, 'progress', 'desc').map((t) => t.id), ['t2', 't3', 't1']);
  assert.deepEqual(sortDownloadTasks(sampleTasks, 'size', 'asc').map((t) => t.id), ['t2', 't3', 't1']);
  assert.deepEqual(sortDownloadTasks(sampleTasks, 'status', 'asc').map((t) => t.id), ['t1', 't3', 't2']);
  assert.ok(parseDownloadSizeBytes(sampleTasks[0]) > parseDownloadSizeBytes(sampleTasks[2]));

  // Combined filter + search + sort
  assert.deepEqual(
    filterAndSortDownloadTasks(sampleTasks, {
      filter: 'all',
      searchQuery: 'Downloads',
      sortBy: 'progress',
      sortDirection: 'asc',
    }).map((t) => t.id),
    ['t1', 't2'],
  );

  // Speed schedule normalization & grid round-trip
  const normalized = normalizeDownloadSpeedSchedule(
    {
      enabled: true,
      altDownloadLimitMib: 999,
      altUploadLimitMib: 0,
      windows: [
        { day: 0, startHour: 0, endHour: 8 },
        { day: 9, startHour: 0, endHour: 8 },
        { day: 1, startHour: 10, endHour: 10 },
      ],
    },
    80,
    20,
  );
  assert.equal(normalized.enabled, true);
  assert.equal(normalized.altDownloadLimitMib, 500);
  assert.equal(normalized.altUploadLimitMib, 1);
  assert.deepEqual(normalized.windows, [{ day: 0, startHour: 0, endHour: 8 }]);

  const grid = scheduleWindowsToHourGrid([
    { day: 0, startHour: 0, endHour: 4 },
    { day: 0, startHour: 4, endHour: 8 },
    { day: 6, startHour: 22, endHour: 24 },
  ]);
  assert.deepEqual(hourGridToScheduleWindows(grid), [
    { day: 0, startHour: 0, endHour: 8 },
    { day: 6, startHour: 22, endHour: 24 },
  ]);
});

test('download bulk action chunks 51 items without truncation and reports partial failures', async () => {
  const ids = Array.from({ length: 51 }, (_, idx) => `qb-task-${idx + 1}`);
  const sentChunks: string[][] = [];
  const confirmedBatches: number[] = [];

  const result = await executeBulkDownloadActionBatches({
    taskIds: ids,
    chunkSize: 50,
    sendBatch: async (chunk) => {
      sentChunks.push([...chunk]);
      if (sentChunks.length === 1) {
        return {
          ok: true,
          status: 200,
          error: null,
          data: {
            ok: true,
            succeededCount: 49,
            failedCount: 1,
            tasks: chunk.slice(0, 49).map((id) => ({
              id,
              name: id,
              sourceUri: '',
              sizeText: '1 MiB',
              downloadSpeedText: '0 B/s',
              uploadSpeedText: '0 B/s',
              etaText: '已暂停',
              percent: 10,
              serverConfirmedCompleted: false,
              status: 'paused' as const,
              category: 'stopped' as const,
              savePath: '/nas/pool0/u10001/data/Downloads',
              peersText: '0',
            })),
          },
        };
      }
      return {
        ok: true,
        status: 200,
        error: null,
        data: {
          ok: true,
          succeededCount: 1,
          failedCount: 0,
          tasks: chunk.map((id) => ({
            id,
            name: id,
            sourceUri: '',
            sizeText: '1 MiB',
            downloadSpeedText: '0 B/s',
            uploadSpeedText: '0 B/s',
            etaText: '已暂停',
            percent: 10,
            serverConfirmedCompleted: false,
            status: 'paused' as const,
            category: 'stopped' as const,
            savePath: '/nas/pool0/u10001/data/Downloads',
            peersText: '0',
          })),
        },
      };
    },
    onChunkConfirmed: (tasks) => {
      confirmedBatches.push(tasks.length);
    },
  });

  assert.equal(sentChunks.length, 2);
  assert.equal(sentChunks[0].length, 50);
  assert.equal(sentChunks[1].length, 1);
  assert.deepEqual(sentChunks[1], ['qb-task-51']);
  assert.equal(result.succeededCount, 50);
  assert.equal(result.failedCount, 1);
  assert.equal(result.unconfirmedCount, 0);
  assert.deepEqual(confirmedBatches, [49, 1]);
});

test('download batch submission matches same-filename torrents by index and isolates file read errors', async () => {
  const mkTask = (id: string, name: string) => ({
    id,
    name,
    sourceUri: '',
    sizeText: '1 MiB',
    downloadSpeedText: '1 MiB/s',
    uploadSpeedText: '0 B/s',
    etaText: '1m',
    percent: 0,
    serverConfirmedCompleted: false,
    status: 'transferring' as const,
    category: 'downloading' as const,
    savePath: '/nas/pool0/u10001/data/Downloads',
    peersText: '1',
  });

  // Case A: Two same-filename torrents where index 0 succeeds and index 1 fails -> only index 1 remains for retry
  const dupRes = await executeBatchDownloadSubmission({
    uris: [],
    torrents: [
      { id: 'tor-1', name: 'same.torrent', file: 'valid-bytes' },
      { id: 'tor-2', name: 'same.torrent', file: 'broken-bytes' },
    ],
    torrentChunkSize: 2,
    readTorrent: async (item) => Buffer.from(item.file).toString('base64'),
    sendUriBatch: async () => ({ ok: true, status: 200, data: { ok: true }, error: null }),
    sendTorrentBatch: async (chunk) => ({
      ok: true,
      status: 200,
      error: null,
      data: {
        ok: true,
        tasks: [mkTask('t-ok', chunk[0].filename)],
        results: [
          { index: 0, filename: chunk[0].filename, ok: true, task: mkTask('t-ok', chunk[0].filename) },
          { index: 1, filename: chunk[1].filename, ok: false, error: '无效的 bencode' },
        ],
      },
    }),
  });
  assert.equal(dupRes.createdTasks.length, 1);
  assert.deepEqual(dupRes.retryTorrentIds, ['tor-2']);
  assert.equal(dupRes.failedCount, 1);

  // Case B: URIs succeed first, then a torrent fails local file read -> URIs are removed & confirmed, unreadable torrent stays with error
  const remainingSnapshots: Array<{ retryUris: string[]; retryTorrentIds: string[] }> = [];
  const confirmedTaskIds: string[] = [];
  const readFailRes = await executeBatchDownloadSubmission({
    uris: ['https://example.org/a.iso', 'https://example.org/b.iso'],
    torrents: [
      { id: 'tor-bad', name: 'unreadable.torrent', file: 'THROW' },
      { id: 'tor-good', name: 'good.torrent', file: 'OK' },
    ],
    readTorrent: async (item) => {
      if (item.file === 'THROW') throw new Error('permission denied');
      return Buffer.from(item.file).toString('base64');
    },
    sendUriBatch: async (chunk) => ({
      ok: true,
      status: 200,
      error: null,
      data: {
        ok: true,
        tasks: chunk.map((u, i) => mkTask(`uri-${i}`, u)),
        results: chunk.map((u, i) => ({ index: i, sourceUri: u, ok: true, task: mkTask(`uri-${i}`, u) })),
      },
    }),
    sendTorrentBatch: async (chunk) => ({
      ok: true,
      status: 200,
      error: null,
      data: {
        ok: true,
        tasks: [mkTask('tor-good-task', chunk[0].filename)],
        results: [{ index: 0, filename: chunk[0].filename, ok: true, task: mkTask('tor-good-task', chunk[0].filename) }],
      },
    }),
    onConfirmedTasks: (tasks) => {
      confirmedTaskIds.push(...tasks.map((t) => t.id));
    },
    onRemainingState: (snap) => {
      remainingSnapshots.push(snap);
    },
  });
  assert.deepEqual(readFailRes.retryUris, []);
  assert.deepEqual(readFailRes.retryTorrentIds, ['tor-bad']);
  assert.equal(readFailRes.failedCount, 1);
  assert.ok(readFailRes.errorMessages.some((m) => m.includes('unreadable.torrent') && m.includes('permission denied')));
  assert.deepEqual(confirmedTaskIds, ['uri-0', 'uri-1', 'tor-good-task']);
  assert.deepEqual(remainingSnapshots[0].retryUris, []);
});

test('download 7-URI batch chunks cleanly and marks timed-out chunk as unconfirmed without discarding confirmed items', async () => {
  const uris = Array.from({ length: 7 }, (_, i) => `https://example.org/file-${i + 1}.iso`);
  const sentChunks: string[][] = [];

  const res = await executeBatchDownloadSubmission({
    uris,
    torrents: [],
    uriChunkSize: 3,
    readTorrent: async () => '',
    sendTorrentBatch: async () => ({ ok: true, status: 200, data: { ok: true }, error: null }),
    sendUriBatch: async (chunk) => {
      sentChunks.push([...chunk]);
      if (sentChunks.length === 1) {
        return {
          ok: true,
          status: 200,
          error: null,
          data: {
            ok: true,
            tasks: chunk.map((u, i) => ({
              id: `t-${i + 1}`,
              name: u,
              sourceUri: u,
              sizeText: '1 MiB',
              downloadSpeedText: '1 MiB/s',
              uploadSpeedText: '0 B/s',
              etaText: '1m',
              percent: 0,
              serverConfirmedCompleted: false,
              status: 'transferring' as const,
              category: 'downloading' as const,
              savePath: '/nas/pool0/u10001/data/Downloads',
              peersText: '1',
            })),
            results: chunk.map((u, i) => ({ index: i, sourceUri: u, ok: true })),
          },
        };
      }
      // Second chunk hits 15s timeout
      return {
        ok: false,
        status: 0,
        data: null,
        error: '请求超时，请检查 NAS 服务运行状态后重试',
        timedOut: true,
        networkError: true,
      };
    },
  });

  // Chunk 1 (3 items) confirmed, Chunk 2 (3 items) unconfirmed (pending verification), Chunk 3 (1 item) unsent -> kept for retry
  assert.equal(sentChunks.length, 2);
  assert.equal(sentChunks[0].length, 3);
  assert.equal(sentChunks[1].length, 3);
  assert.equal(res.createdTasks.length, 3);
  assert.equal(res.failedCount, 0);
  assert.deepEqual(res.unconfirmedUris, uris.slice(3, 6));
  assert.deepEqual(res.retryUris, uris.slice(6));
});

test('download speed schedule poll merge updates activeSpeedMode and distinguishes target vs engine-confirmed limits', () => {
  const initial = createInitialDownloadSpeedStatus(80, 20);
  assert.equal(initial.activeSpeedMode, 'default');
  assert.equal(initial.speedScheduleSyncStatus, 'synced');

  // Boundary transition failed: engine still confirmed at 80/20 while target is alternative 25/6
  const failedPoll = mergeDownloadSpeedStatusSnapshot(initial, {
    speedLimits: { downloadLimitMib: 80, uploadLimitMib: 20 },
    speedSchedule: {
      enabled: true,
      altDownloadLimitMib: 25,
      altUploadLimitMib: 6,
      windows: [{ day: 0, startHour: 0, endHour: 8 }],
    },
    activeSpeedMode: 'default',
    effectiveSpeedLimits: { downloadLimitMib: 80, uploadLimitMib: 20 },
    scheduledSpeedMode: 'alternative',
    scheduledSpeedLimits: { downloadLimitMib: 25, uploadLimitMib: 6 },
    speedScheduleSyncStatus: 'error',
    speedScheduleError: 'engine unreachable',
  });
  assert.equal(failedPoll.activeSpeedMode, 'default');
  assert.deepEqual(failedPoll.effectiveSpeedLimits, { downloadLimitMib: 80, uploadLimitMib: 20 });
  assert.equal(failedPoll.scheduledSpeedMode, 'alternative');
  assert.deepEqual(failedPoll.scheduledSpeedLimits, { downloadLimitMib: 25, uploadLimitMib: 6 });
  assert.equal(failedPoll.speedScheduleSyncStatus, 'error');
  assert.equal(failedPoll.speedScheduleError, 'engine unreachable');

  // Next poll succeeds: activeSpeedMode switches to alternative and clears error
  const recoveredPoll = mergeDownloadSpeedStatusSnapshot(failedPoll, {
    activeSpeedMode: 'alternative',
    effectiveSpeedLimits: { downloadLimitMib: 25, uploadLimitMib: 6 },
    scheduledSpeedMode: 'alternative',
    scheduledSpeedLimits: { downloadLimitMib: 25, uploadLimitMib: 6 },
    speedScheduleSyncStatus: 'synced',
    speedScheduleError: null,
  });
  assert.equal(recoveredPoll.activeSpeedMode, 'alternative');
  assert.deepEqual(recoveredPoll.effectiveSpeedLimits, { downloadLimitMib: 25, uploadLimitMib: 6 });
  assert.equal(recoveredPoll.speedScheduleSyncStatus, 'synced');
  assert.equal(recoveredPoll.speedScheduleError, null);

  // Restart with first apply failing: backend reports activeSpeedMode='unknown' and effectiveSpeedLimits=null
  const restartUnknown = mergeDownloadSpeedStatusSnapshot(initial, {
    speedLimits: { downloadLimitMib: 80, uploadLimitMib: 20 },
    speedSchedule: {
      enabled: true,
      altDownloadLimitMib: 25,
      altUploadLimitMib: 6,
      windows: [{ day: 0, startHour: 0, endHour: 8 }],
    },
    activeSpeedMode: 'unknown',
    effectiveSpeedLimits: null,
    scheduledSpeedMode: 'default',
    scheduledSpeedLimits: { downloadLimitMib: 80, uploadLimitMib: 20 },
    speedScheduleSyncStatus: 'error',
    speedScheduleError: 'engine starting up',
  });
  assert.equal(restartUnknown.activeSpeedMode, 'unknown');
  assert.equal(restartUnknown.effectiveSpeedLimits, null);
  assert.equal(restartUnknown.speedScheduleSyncStatus, 'error');
  assert.deepEqual(restartUnknown.scheduledSpeedLimits, { downloadLimitMib: 80, uploadLimitMib: 20 });
});

test('download unconfirmed items stay intact when verification refresh fails and only clear confirmed items on success', () => {
  const targetDir = '/nas/pool0/u10001/data/Downloads';
  const pending: UnconfirmedDownloadSubmitItem[] = [
    { kind: 'uri', label: 'https://example.org/part-4.iso', sourceUri: 'https://example.org/part-4.iso', savePath: targetDir, existingTaskIds: ['t-1', 't-2', 't-3'] },
    { kind: 'uri', label: 'https://example.org/part-5.iso', sourceUri: 'https://example.org/part-5.iso', savePath: targetDir, existingTaskIds: ['t-1', 't-2', 't-3'] },
    { kind: 'uri', label: 'https://example.org/part-6.iso', sourceUri: 'https://example.org/part-6.iso', savePath: targetDir, existingTaskIds: ['t-1', 't-2', 't-3'] },
  ];

  // GET /api/status disconnects -> all 3 pending items must remain intact
  const afterFailedRefresh = reconcileUnconfirmedDownloadItemsAfterRefresh(pending, false, []);
  assert.deepEqual(afterFailedRefresh, pending);

  // Subsequent GET succeeds with only part-4 confirmed as a new task in targetDir -> keep part-5 & part-6 until verified or dismissed
  const afterPartialRefresh = reconcileUnconfirmedDownloadItemsAfterRefresh(afterFailedRefresh, true, [
    { id: 't-4', sourceUri: 'https://example.org/part-4.iso', savePath: targetDir },
  ]);
  assert.deepEqual(
    afterPartialRefresh.map((item) => item.label),
    [
      'https://example.org/part-5.iso',
      'https://example.org/part-6.iso',
    ],
  );

  // Once all remaining items appear as new tasks in targetDir -> cleared
  const afterFullRefresh = reconcileUnconfirmedDownloadItemsAfterRefresh(afterPartialRefresh, true, [
    { id: 't-5', sourceUri: 'https://example.org/part-5.iso', savePath: targetDir },
    { id: 't-6', sourceUri: 'https://example.org/part-6.iso', savePath: targetDir },
  ]);
  assert.deepEqual(afterFullRefresh, []);
});

test('download submitting remaining 7th URI alone after partial timeout preserves prior 4-6 unconfirmed items', async () => {
  const targetDir = '/nas/pool0/u10001/data/Downloads';
  const uris = Array.from({ length: 7 }, (_, i) => `https://example.org/part-${i + 1}.iso`);
  let currentInput = uris.join('\n');
  let prevRetryUris = [...uris];
  const knownTaskIds = new Set<string>(['existing-0']);
  let unconfirmed: UnconfirmedDownloadSubmitItem[] = [];

  // Step 1: Submit 7 URIs -> 1-3 succeed, 4-6 time out (unconfirmed), 7 remains in draft input
  let chunkCalls = 0;
  const firstBatch = await executeBatchDownloadSubmission({
    uris,
    torrents: [],
    uriChunkSize: 3,
    readTorrent: async () => '',
    sendTorrentBatch: async () => ({ ok: true, status: 200, data: { ok: true }, error: null }),
    sendUriBatch: async (chunk) => {
      chunkCalls += 1;
      if (chunkCalls === 1) {
        return {
          ok: true,
          status: 200,
          error: null,
          data: {
            ok: true,
            tasks: chunk.map((u, i) => ({
              id: `t-${i + 1}`,
              name: u,
              sourceUri: u,
              sizeText: '1 MiB',
              downloadSpeedText: '1 MiB/s',
              uploadSpeedText: '0 B/s',
              etaText: '1m',
              percent: 0,
              serverConfirmedCompleted: false,
              status: 'transferring' as const,
              category: 'downloading' as const,
              savePath: targetDir,
              peersText: '1',
            })),
            results: chunk.map((u, i) => ({ index: i, sourceUri: u, ok: true })),
          },
        };
      }
      return {
        ok: false,
        status: 0,
        data: null,
        error: '请求超时',
        timedOut: true,
        networkError: true,
      };
    },
    onConfirmedTasks: (chunkTasks) => {
      for (const t of chunkTasks) knownTaskIds.add(t.id);
    },
    onRemainingState: ({ retryUris }) => {
      const settled = computeSettledDownloadUris(prevRetryUris, retryUris);
      prevRetryUris = [...retryUris];
      currentInput = removeSettledDownloadUrisFromInput(currentInput, settled);
    },
  });

  const existingIdsSnapshot = [...knownTaskIds];
  unconfirmed = mergeUnconfirmedDownloadItems(
    unconfirmed,
    firstBatch.unconfirmedUris.map((uri) => ({
      kind: 'uri' as const,
      label: uri,
      sourceUri: uri,
      savePath: targetDir,
      existingTaskIds: existingIdsSnapshot,
    })),
  );
  assert.equal(currentInput, uris[6]);
  assert.deepEqual(
    unconfirmed.map((item) => item.label),
    uris.slice(3, 6),
  );

  // Step 2: Refresh fails -> 4-6 stay intact
  unconfirmed = reconcileUnconfirmedDownloadItemsAfterRefresh(unconfirmed, false, []);
  assert.deepEqual(
    unconfirmed.map((item) => item.label),
    uris.slice(3, 6),
  );

  // Step 3: Remaining 7th URI is submitted alone and succeeds (creating t-7)
  const remainingSingleUri = parseBatchDownloadUris(currentInput)[0];
  assert.equal(remainingSingleUri, uris[6]);
  currentInput = removeSettledDownloadUrisFromInput(currentInput, [remainingSingleUri]);
  unconfirmed = recordConfirmedTaskIdsOnUnconfirmedItems(unconfirmed, ['t-7']);

  // Draft input is now empty, while prior 4-6 unconfirmed items remain intact (never wiped by 7th success)
  assert.equal(currentInput, '');
  assert.deepEqual(
    unconfirmed.map((item) => item.label),
    uris.slice(3, 6),
  );
  assert.ok(unconfirmed.every((item) => item.existingTaskIds.includes('t-7')));

  // Step 4: Even if another later single URI also disconnects, it merges with 4-6 instead of overwriting them
  unconfirmed = mergeUnconfirmedDownloadItems(unconfirmed, [
    {
      kind: 'uri',
      label: 'https://example.org/part-8.iso',
      sourceUri: 'https://example.org/part-8.iso',
      savePath: targetDir,
      existingTaskIds: [...existingIdsSnapshot, 't-7'],
    },
  ]);
  assert.equal(unconfirmed.length, 4);
  assert.deepEqual(
    unconfirmed.map((item) => item.label),
    [...uris.slice(3, 6), 'https://example.org/part-8.iso'],
  );
});

test('download refresh returning only historical same-URL task does not clear unconfirmed item and matches one-to-one', () => {
  const sameUrl = 'https://example.org/release.iso';
  const oldArchiveDir = '/nas/pool0/u10001/data/archive';
  const newDownloadsDir = '/nas/pool0/u10001/data/Downloads';

  // Motrix already has archive/release.iso (id: old-1); user submits same URL to Downloads and POST disconnects
  const pending: UnconfirmedDownloadSubmitItem[] = [
    {
      kind: 'uri',
      label: sameUrl,
      sourceUri: sameUrl,
      savePath: newDownloadsDir,
      existingTaskIds: ['old-1'],
    },
  ];

  // Refresh returns only the old task in archive/ -> must NOT clear the unconfirmed item
  const afterOldOnly = reconcileUnconfirmedDownloadItemsAfterRefresh(pending, true, [
    { id: 'old-1', sourceUri: sameUrl, savePath: oldArchiveDir },
  ]);
  assert.equal(afterOldOnly.length, 1);

  // Even if the historical task ID already existed in the same Downloads directory -> still must NOT clear
  const afterSameDirOldId = reconcileUnconfirmedDownloadItemsAfterRefresh(pending, true, [
    { id: 'old-1', sourceUri: sameUrl, savePath: newDownloadsDir },
  ]);
  assert.equal(afterSameDirOldId.length, 1);

  // Even if a brand-new task ID has the same URL but a different directory -> still must NOT clear
  const afterWrongDirNewId = reconcileUnconfirmedDownloadItemsAfterRefresh(pending, true, [
    { id: 'new-other-dir', sourceUri: sameUrl, savePath: oldArchiveDir },
  ]);
  assert.equal(afterWrongDirNewId.length, 1);

  // One new record in the matching Downloads directory clears at most one pending item (one-to-one)
  const twoPendingSameUrl: UnconfirmedDownloadSubmitItem[] = [
    pending[0],
    {
      kind: 'uri',
      label: sameUrl,
      sourceUri: sameUrl,
      savePath: newDownloadsDir,
      existingTaskIds: ['old-1'],
    },
  ];
  const singleNewTaskSnapshot = [
    { id: 'old-1', sourceUri: sameUrl, savePath: oldArchiveDir },
    { id: 'new-1', sourceUri: sameUrl, savePath: `${newDownloadsDir}/` },
  ];
  const afterFirstRefresh = reconcileUnconfirmedDownloadItemsAfterRefresh(
    twoPendingSameUrl,
    true,
    singleNewTaskSnapshot,
  );
  assert.equal(afterFirstRefresh.length, 1);
  assert.equal(afterFirstRefresh[0].label, sameUrl);
  assert.ok(afterFirstRefresh[0].existingTaskIds.includes('new-1'));

  // Repeating refresh with the exact same snapshot must not reuse 'new-1' (2 -> 1 -> 1)
  const afterSecondSameRefresh = reconcileUnconfirmedDownloadItemsAfterRefresh(
    afterFirstRefresh,
    true,
    singleNewTaskSnapshot,
  );
  assert.equal(afterSecondSameRefresh.length, 1);
  assert.equal(afterSecondSameRefresh[0].label, sameUrl);

  // Only when a genuinely distinct second task ID appears does the remaining item clear to 0
  const afterSecondDistinctTaskRefresh = reconcileUnconfirmedDownloadItemsAfterRefresh(
    afterSecondSameRefresh,
    true,
    [
      ...singleNewTaskSnapshot,
      { id: 'new-2', sourceUri: sameUrl, savePath: newDownloadsDir },
    ],
  );
  assert.equal(afterSecondDistinctTaskRefresh.length, 0);
});

test('download delayed 2-URI submission removes only submitted snapshot items and preserves a newly typed 3rd draft URI', async () => {
  const submittedSnapshot = ['https://example.org/one.iso', 'https://example.org/two.iso'];
  let currentInput = submittedSnapshot.join('\n');
  let prevRetryUris = [...submittedSnapshot];

  const res = await executeBatchDownloadSubmission({
    uris: submittedSnapshot,
    torrents: [],
    uriChunkSize: 3,
    readTorrent: async () => '',
    sendTorrentBatch: async () => ({ ok: true, status: 200, data: { ok: true }, error: null }),
    sendUriBatch: async (chunk) => {
      // Simulate a 3rd draft URI being added while the 2-item request is in flight
      currentInput = `${currentInput}\nhttps://example.org/three-draft.iso`;
      return {
        ok: true,
        status: 200,
        error: null,
        data: {
          ok: true,
          tasks: chunk.map((u, i) => ({
            id: `draft-t-${i + 1}`,
            name: u,
            sourceUri: u,
            sizeText: '1 MiB',
            downloadSpeedText: '1 MiB/s',
            uploadSpeedText: '0 B/s',
            etaText: '1m',
            percent: 0,
            serverConfirmedCompleted: false,
            status: 'transferring' as const,
            category: 'downloading' as const,
            savePath: '/nas/pool0/u10001/data/Downloads',
            peersText: '1',
          })),
          results: chunk.map((u, i) => ({ index: i, sourceUri: u, ok: true })),
        },
      };
    },
    onRemainingState: ({ retryUris }) => {
      const settled = computeSettledDownloadUris(prevRetryUris, retryUris);
      prevRetryUris = [...retryUris];
      currentInput = removeSettledDownloadUrisFromInput(currentInput, settled);
    },
  });

  assert.equal(res.createdTasks.length, 2);
  assert.deepEqual(res.retryUris, []);
  // Only the 2 submitted snapshot items were removed; the 3rd draft URI survives intact
  assert.equal(currentInput, 'https://example.org/three-draft.iso');
});

test('isDownloadEngineHealthy collapses only when running, sufficient disk, no redeploy needed, no external conflict, and idle', () => {
  const healthy = normalizeDownloadEngineStatusPayload(
    {
      managedEngine: {
        containerName: 'xiaomi-hub-qbittorrent',
        exists: true,
        running: true,
        status: 'running',
        loopbackBind: '127.0.0.1:18088',
        idleIoHardening: { applied: true, needsRedeploy: false, summary: '' },
      },
      diskSpace: { sufficient: true, freeMiB: 2048, minRequiredMiB: 512 },
      bridgeNat: { docker0Cidr: '172.17.0.0/16', natNeeded: false, masqueradeRuleActive: true },
    },
    'qbittorrent',
  );
  assert.ok(healthy !== null);
  assert.equal(isDownloadEngineHealthy(healthy, false), true);
  assert.equal(isDownloadEngineHealthy(healthy, true), false);
  assert.equal(isDownloadEngineHealthy(null, false), false);
  assert.equal(
    isDownloadEngineHealthy({ ...healthy, managedEngine: { ...healthy.managedEngine, running: false } }, false),
    false,
  );
  assert.equal(
    isDownloadEngineHealthy({ ...healthy, diskSpace: { ...healthy.diskSpace, sufficient: false } }, false),
    false,
  );
  assert.equal(
    isDownloadEngineHealthy(
      {
        ...healthy,
        managedEngine: {
          ...healthy.managedEngine,
          idleIoHardening: { ...healthy.managedEngine.idleIoHardening, applied: false, needsRedeploy: true, summary: 'needs redeploy' },
        },
      },
      false,
    ),
    false,
  );
  assert.equal(
    isDownloadEngineHealthy(
      { ...healthy, managedEngine: { ...healthy.managedEngine, status: 'external_conflict' } },
      false,
    ),
    false,
  );
});

test('isDockerComposeEngineHealthy and resolveDockerComposeEnginePresentation separate active engine availability from managed copy state', () => {
  const managedReady = {
    available: true,
    source: 'managed_binary' as const,
    version: 'v2.40.3',
    binaryPath: '/data/plugin/dockerctl/bin/docker-compose',
    managedInstalled: true,
    managedBinaryPath: '/data/plugin/dockerctl/bin/docker-compose',
    managedTrusted: true,
    canUninstallManaged: true,
    defaultRelease: { version: 'v2.40.3', url: 'https://example.com', sha256: 'abc' },
  };
  assert.equal(isDockerComposeEngineHealthy(managedReady, false), true);
  assert.equal(isDockerComposeEngineHealthy(managedReady, true), false);
  assert.equal(isDockerComposeEngineHealthy(null, false), false);
  assert.equal(isDockerComposeEngineHealthy({ ...managedReady, available: false }, false), false);
  assert.equal(isDockerComposeEngineHealthy({ ...managedReady, managedTrusted: false }, false), false);

  // Native plugin available while managed copy is NOT installed (backend sets managedTrusted=false)
  const nativeWithoutManaged = {
    ...managedReady,
    available: true,
    source: 'native_plugin' as const,
    version: 'v2.32.4',
    binaryPath: '/usr/libexec/docker/cli-plugins/docker-compose',
    managedInstalled: false,
    managedTrusted: false,
    canUninstallManaged: false,
  };
  assert.equal(isDockerComposeEngineHealthy(nativeWithoutManaged, false), true);
  const nativePres = resolveDockerComposeEnginePresentation(nativeWithoutManaged, true);
  assert.equal(nativePres.activeAvailable, true);
  assert.equal(nativePres.statusBadge.label, '● 已就绪');
  assert.equal(nativePres.statusBadge.tone, 'hg-pill-ok');
  assert.equal(nativePres.activeEngineLabel, '原生插件 · v2.32.4');
  assert.equal(nativePres.managedCopyLabel, '受管副本：未安装');
  assert.equal(nativePres.managedCopyUntrusted, false);

  // External binary available while managed copy is NOT installed
  const externalWithoutManaged = {
    ...nativeWithoutManaged,
    source: 'external_binary' as const,
    binaryPath: '/usr/local/bin/docker-compose',
  };
  assert.equal(isDockerComposeEngineHealthy(externalWithoutManaged, false), true);
  const extPres = resolveDockerComposeEnginePresentation(externalWithoutManaged, true);
  assert.equal(extPres.activeAvailable, true);
  assert.equal(extPres.statusBadge.label, '● 已就绪');
  assert.equal(extPres.activeEngineLabel, '外部二进制 · v2.32.4');
  assert.equal(extPres.managedCopyLabel, '受管副本：未安装');

  // Native plugin available while an untrusted managed copy also exists on disk
  const nativeWithUntrustedManaged = {
    ...nativeWithoutManaged,
    managedInstalled: true,
    managedTrusted: false,
    canUninstallManaged: true,
  };
  assert.equal(isDockerComposeEngineHealthy(nativeWithUntrustedManaged, false), true);
  const nativeUntrustedPres = resolveDockerComposeEnginePresentation(nativeWithUntrustedManaged, true);
  assert.equal(nativeUntrustedPres.activeAvailable, true);
  assert.equal(nativeUntrustedPres.statusBadge.label, '● 已就绪');
  assert.equal(nativeUntrustedPres.managedCopyUntrusted, true);
  assert.match(nativeUntrustedPres.managedCopyLabel, /校验未通过/);

  // No active engine and untrusted managed copy
  const missingUntrusted = {
    ...managedReady,
    available: false,
    source: 'missing' as const,
    managedInstalled: true,
    managedTrusted: false,
  };
  assert.equal(isDockerComposeEngineHealthy(missingUntrusted, false), false);
  const missingUntrustedPres = resolveDockerComposeEnginePresentation(missingUntrusted, true);
  assert.equal(missingUntrustedPres.activeAvailable, false);
  assert.equal(missingUntrustedPres.statusBadge.tone, 'hg-pill-danger');
});

test('filterSelectedContainerIds prunes invisible selections when switching Compose stack filter', () => {
  const containers = [
    {
      id: 'c1',
      name: 'jellyfin',
      image: 'jellyfin/jellyfin:latest',
      state: 'running' as const,
      statusText: 'Up',
      ports: '8096',
      cpuPercent: 1,
      memoryText: '200 MB',
      restartPolicy: 'unless-stopped' as const,
      composeProject: 'media-stack',
    },
    {
      id: 'c2',
      name: 'homeassistant',
      image: 'ghcr.io/home-assistant/home-assistant:stable',
      state: 'running' as const,
      statusText: 'Up',
      ports: '8123',
      cpuPercent: 2,
      memoryText: '300 MB',
      restartPolicy: 'unless-stopped' as const,
      composeProject: 'home-automation',
    },
  ];
  assert.deepEqual(filterSelectedContainerIds(['c1', 'c2'], containers, null), ['c1', 'c2']);
  assert.deepEqual(filterSelectedContainerIds(['c1', 'c2'], containers, 'media-stack'), ['c1']);
  assert.deepEqual(filterSelectedContainerIds(['c1'], containers, 'home-automation'), []);
  assert.deepEqual(filterSelectedContainerIds(['c1', 'missing'], containers, null), ['c1']);
});

test('shouldConfirmComposeStackNameSwitch prompts only when YAML draft is non-empty and target stack changes', () => {
  assert.equal(shouldConfirmComposeStackNameSwitch('', 'media-stack', ''), false);
  assert.equal(shouldConfirmComposeStackNameSwitch('other-stack', 'media-stack', '   \n  '), false);
  assert.equal(shouldConfirmComposeStackNameSwitch('media-stack', 'media-stack', 'services:\n  web:\n    image: nginx'), false);
  assert.equal(shouldConfirmComposeStackNameSwitch('media-stack', 'home-automation', 'services:\n  web:\n    image: nginx'), true);
  assert.equal(shouldConfirmComposeStackNameSwitch('', 'home-automation', 'services:\n  web:\n    image: nginx'), true);
});

test('buildDockerComposeStackRows merges stacks, unconfirmed deployments, and associated container counts', () => {
  const rows = buildDockerComposeStackRows(
    [
      { name: 'media-stack', updatedAt: 1_762_600_000 },
      { name: 'home-automation', updatedAt: 1_762_500_000_000, pendingUpdate: true },
    ],
    [
      { name: 'home-automation', kind: 'update', updatedAt: 1_762_550_000 },
      { name: 'fresh-draft', kind: 'create', updatedAt: 1_762_650_000 },
    ],
    [
      {
        id: 'c1',
        name: 'jellyfin',
        image: 'jellyfin/jellyfin:latest',
        state: 'running',
        statusText: 'Up',
        ports: '8096',
        cpuPercent: 1,
        memoryText: '200 MB',
        restartPolicy: 'unless-stopped',
        composeProject: 'media-stack',
      },
      {
        id: 'c2',
        name: 'sonarr',
        image: 'lscr.io/linuxserver/sonarr:latest',
        state: 'exited',
        statusText: 'Exited',
        ports: '8989',
        cpuPercent: 0,
        memoryText: '0 MB',
        restartPolicy: 'unless-stopped',
        composeProject: 'media-stack',
      },
    ],
  );
  assert.equal(rows.length, 3);
  assert.deepEqual(rows[0], {
    name: 'media-stack',
    updatedAt: 1_762_600_000,
    pendingBadge: null,
    containerCount: 2,
    runningContainerCount: 1,
  });
  assert.deepEqual(rows[1], {
    name: 'home-automation',
    updatedAt: 1_762_500_000_000,
    pendingBadge: '更新待确认',
    containerCount: 0,
    runningContainerCount: 0,
  });
  assert.deepEqual(rows[2], {
    name: 'fresh-draft',
    updatedAt: 1_762_650_000,
    pendingBadge: '新建待确认',
    containerCount: 0,
    runningContainerCount: 0,
  });
  assert.equal(formatComposeStackUpdatedAt(0), '--');
  assert.equal(formatComposeStackUpdatedAt(Number.NaN), '--');
  assert.match(formatComposeStackUpdatedAt(1_762_600_000), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
  assert.match(formatComposeStackUpdatedAt(1_762_600_000_000), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
});

test('Docker single-container resource limits, JSON config import/export, and overview normalization', () => {
  assert.equal(formatDockerCpuLimit(0), '不限');
  assert.equal(formatDockerCpuLimit(2), '2 核');
  assert.equal(formatDockerCpuLimit(1.5), '1.5 核');
  assert.equal(formatDockerMemoryLimit(0), '不限');
  assert.equal(formatDockerMemoryLimit(512 * 1024 * 1024), '512 MiB');
  assert.equal(formatDockerMemoryLimit(2 * 1024 * 1024 * 1024), '2 GiB');

  assert.deepEqual(validateDockerResourceLimitInput('', ''), {
    ok: true,
    cpuLimitCores: 0,
    memoryLimitBytes: 0,
  });
  assert.deepEqual(validateDockerResourceLimitInput('2.5', '1024'), {
    ok: true,
    cpuLimitCores: 2.5,
    memoryLimitBytes: 1024 * 1024 * 1024,
  });
  assert.equal(validateDockerResourceLimitInput('-1', '').ok, false);
  assert.equal(validateDockerResourceLimitInput('0.01', '').ok, false);
  const lowMem = validateDockerResourceLimitInput('', '8');
  assert.equal(lowMem.ok, false);
  assert.match(lowMem.error, /16/);
  assert.match(lowMem.error, /1048576/);
  const highMem = validateDockerResourceLimitInput('', '1048577');
  assert.equal(highMem.ok, false);
  assert.match(highMem.error, /16/);
  assert.match(highMem.error, /1048576/);

  assert.deepEqual(
    validateDockerWizardBasicStep({ name: '  ', image: 'nginx:alpine', cpuInput: '', memoryMibInput: '' }),
    { ok: false, error: '请填写容器名称' },
  );
  assert.deepEqual(
    validateDockerWizardBasicStep({ name: 'web-a', image: '   ', cpuInput: '', memoryMibInput: '' }),
    { ok: false, error: '请填写目标镜像名称与标签' },
  );
  assert.equal(
    validateDockerWizardBasicStep({ name: 'web-a', image: 'nginx:alpine', cpuInput: '', memoryMibInput: '1048577' }).ok,
    false,
  );
  assert.deepEqual(
    validateDockerWizardBasicStep({ name: ' web-a ', image: ' nginx:alpine ', cpuInput: '1.5', memoryMibInput: '512' }),
    {
      ok: true,
      trimmedName: 'web-a',
      trimmedImage: 'nginx:alpine',
      cpuLimitCores: 1.5,
      memoryLimitBytes: 512 * 1024 * 1024,
    },
  );

  const normalized = normalizeDockerContainerConfigSpec({
    name: 'demo-web',
    image: 'nginx:alpine',
    restartPolicy: 'unless-stopped',
    network: 'bridge',
    ports: [{ hostPort: 8080, containerPort: 80, protocol: 'tcp' }],
    mounts: [{ type: 'bind', source: '/nas/pool0/owner/data/web', target: '/usr/share/nginx/html', readOnly: true }],
    env: [{ key: 'TZ', value: 'Asia/Shanghai' }],
    cpuLimitCores: 2,
    memoryLimitBytes: 512 * 1024 * 1024,
  });
  assert.ok(normalized);
  assert.equal(normalized.name, 'demo-web');
  assert.equal(normalized.ports.length, 1);
  assert.equal(normalized.mounts.length, 1);

  const parsed = parseImportedDockerContainerConfigJson(JSON.stringify({ config: normalized }));
  assert.equal(parsed.ok, true);
  assert.equal(parsed.config?.image, 'nginx:alpine');
  assert.equal(parseImportedDockerContainerConfigJson('{not json').ok, false);

  const overview = normalizeDockerOverviewPayload({
    containers: [
      {
        id: 'c1',
        name: 'jellyfin-hw',
        image: 'jellyfin/jellyfin:10.9.11',
        state: 'running',
        statusText: 'Up',
        ports: '8096->8096/tcp',
        cpuPercent: 5,
        memoryText: '256 MB',
        cpuLimitCores: 2,
        memoryLimitBytes: 1024 * 1024 * 1024,
        restartPolicy: 'unless-stopped',
      },
    ],
  });
  assert.ok(overview);
  assert.equal(overview.containers[0].cpuLimitCores, 2);
  assert.equal(overview.containers[0].memoryLimitBytes, 1024 * 1024 * 1024);

  const hpCreate = parseHostPrivilegeConfirmPayload(
    {
      errorCode: 'HOST_PRIVILEGE_CONFIRM_REQUIRED',
      actionKind: 'container_create',
      containerName: 'priv-app',
      findings: [{ code: 'PRIVILEGED', severity: 'high', title: '特权模式', detail: 'privileged: true' }],
    },
    'container_create',
  );
  assert.ok(hpCreate);
  assert.equal(hpCreate.actionKind, 'container_create');
  assert.equal(hpCreate.containerName, 'priv-app');
});

function createSyntheticFileReaderPool() {
  const readers: Array<
    DockerWizardFileReaderLike & {
      aborted: boolean;
      triggerLoad: (text: string) => void;
      triggerError: () => void;
    }
  > = [];
  const createReader = () => {
    const synthetic: DockerWizardFileReaderLike & {
      aborted: boolean;
      triggerLoad: (text: string) => void;
      triggerError: () => void;
    } = {
      result: null,
      onload: null,
      onerror: null,
      onabort: null,
      aborted: false,
      abort() {
        this.aborted = true;
        this.onabort?.({} as ProgressEvent<FileReader>);
      },
      readAsText() {
        // Deferred synthetic read completed by test driver.
      },
      triggerLoad(text: string) {
        this.result = text;
        this.onload?.({} as ProgressEvent<FileReader>);
      },
      triggerError() {
        this.onerror?.({} as ProgressEvent<FileReader>);
      },
    };
    readers.push(synthetic);
    return synthetic;
  };
  return { readers, createReader };
}

test('Docker wizard FileReader import prevents A->B cross-session draft pollution', () => {
  const { readers, createReader } = createSyntheticFileReaderPool();
  const controller = createDockerWizardFileImportController(createReader);

  // Synthetic wizard form state (name, image, step, error, statusNotice).
  const form = {
    name: 'target-a',
    image: 'nginx:1.25',
    step: 'storage' as 'basic' | 'network' | 'storage',
    error: null as string | null,
    statusNotice: null as string | null,
  };

  // Session A opens and begins reading file A.
  controller.beginSession();
  controller.readFile(new Blob(['{}']), {
    onSuccess: (cfg) => {
      form.name = cfg.name;
      form.image = cfg.image;
      form.step = 'basic';
      form.error = null;
      form.statusNotice = `已导入容器 JSON 配置（镜像：${cfg.image}），请核对后提交`;
    },
    onError: (err) => {
      form.error = err;
    },
  });
  assert.equal(readers.length, 1);

  // Close Session A and open Session B for target B.
  controller.invalidateSession();
  assert.equal(readers[0].aborted, true);
  controller.beginSession();
  form.name = 'target-b';
  form.image = 'redis:7-alpine';
  form.step = 'basic';
  form.error = null;
  form.statusNotice = null;

  // Stale FileReader from Session A completes (both success and error callbacks must be ignored).
  readers[0].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'stale-a', image: 'alpine:3.19' }),
  );
  assert.equal(form.name, 'target-b');
  assert.equal(form.image, 'redis:7-alpine');
  assert.equal(form.error, null);
  assert.equal(form.statusNotice, null);

  readers[0].triggerError();
  assert.equal(form.name, 'target-b');
  assert.equal(form.error, null);
  assert.equal(form.statusNotice, null);
});

test('Docker wizard FileReader import ignores out-of-order completion and pasted-JSON override', () => {
  const { readers, createReader } = createSyntheticFileReaderPool();
  const controller = createDockerWizardFileImportController(createReader);

  const form = {
    name: '',
    image: '',
    step: 'storage' as 'basic' | 'network' | 'storage',
    error: null as string | null,
    statusNotice: null as string | null,
  };
  const callbacks = {
    onSuccess: (cfg: { name: string; image: string }) => {
      form.name = cfg.name;
      form.image = cfg.image;
      form.step = 'basic';
      form.error = null;
      form.statusNotice = `已导入容器 JSON 配置（镜像：${cfg.image}），请核对后提交`;
    },
    onError: (err: string) => {
      form.error = err;
    },
  };

  controller.beginSession();
  // Start reading file 1, then start reading file 2 before file 1 finishes.
  controller.readFile(new Blob(['{}']), callbacks);
  controller.readFile(new Blob(['{}']), callbacks);
  assert.equal(readers.length, 2);
  assert.equal(readers[0].aborted, true);
  assert.equal(readers[1].aborted, false);

  // File 2 finishes first -> updates form and returns wizard to basic step.
  readers[1].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'newer-app', image: 'nginx:1.27' }),
  );
  assert.equal(form.name, 'newer-app');
  assert.equal(form.image, 'nginx:1.27');
  assert.equal(form.step, 'basic');
  assert.match(form.statusNotice ?? '', /nginx:1\.27/);

  // File 1 finishes later (both onload and onerror) -> must NOT overwrite file 2's imported draft.
  readers[0].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'older-app', image: 'busybox:latest' }),
  );
  assert.equal(form.name, 'newer-app');
  assert.equal(form.image, 'nginx:1.27');
  assert.equal(form.error, null);
  assert.match(form.statusNotice ?? '', /nginx:1\.27/);

  readers[0].triggerError();
  assert.equal(form.error, null);

  // Start reading file 3, then user applies pasted JSON before file 3 completes.
  controller.readFile(new Blob(['{}']), callbacks);
  controller.cancelPendingRead();
  assert.equal(readers[2].aborted, true);
  form.name = 'pasted-app';
  form.image = 'caddy:2';
  readers[2].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'late-file', image: 'httpd:2' }),
  );
  assert.equal(form.name, 'pasted-app');
  assert.equal(form.image, 'caddy:2');
});

test('Docker wizard import blocks paste and file import while busy without mutating visible draft', () => {
  const { readers, createReader } = createSyntheticFileReaderPool();
  const controller = createDockerWizardFileImportController(createReader);

  const form = {
    name: 'submitting-app',
    image: 'nginx:1.25',
    step: 'storage' as 'basic' | 'network' | 'storage',
    error: null as string | null,
    statusNotice: null as string | null,
  };
  const callbacks = {
    onSuccess: (cfg: { name: string; image: string }) => {
      form.name = cfg.name;
      form.image = cfg.image;
      form.step = 'basic';
      form.error = null;
      form.statusNotice = `已导入容器 JSON 配置（镜像：${cfg.image}），请核对后提交`;
    },
    onError: (err: string) => {
      form.error = err;
    },
  };

  controller.beginSession();
  // Capture a stale busy snapshot (false) before entering busy to verify handler relies on live controller state.
  const staleBusy = controller.isBusy();
  assert.equal(staleBusy, false);

  controller.setBusy(true);
  assert.equal(controller.isBusy(), true);

  // Pasting valid or invalid JSON during busy must be blocked and leave draft/step/error untouched.
  const validPasteApplied = controller.importJsonText(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'hijack-app', image: 'alpine:3.19' }),
    callbacks,
  );
  assert.equal(validPasteApplied, false);
  assert.equal(form.name, 'submitting-app');
  assert.equal(form.image, 'nginx:1.25');
  assert.equal(form.step, 'storage');
  assert.equal(form.error, null);
  assert.equal(form.statusNotice, null);

  const invalidPasteApplied = controller.importJsonText('{not-json', callbacks);
  assert.equal(invalidPasteApplied, false);
  assert.equal(form.error, null);

  // Starting a file read during busy must also be blocked without creating a reader.
  const fileStarted = controller.readFile(new Blob(['{}']), callbacks);
  assert.equal(fileStarted, false);
  assert.equal(readers.length, 0);

  // After busy ends (e.g. submit failed and modal remains open), paste import works again and jumps to basic.
  controller.setBusy(false);
  const afterBusyApplied = controller.importJsonText(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'after-busy-app', image: 'redis:7-alpine' }),
    callbacks,
  );
  assert.equal(afterBusyApplied, true);
  assert.equal(form.name, 'after-busy-app');
  assert.equal(form.image, 'redis:7-alpine');
  assert.equal(form.step, 'basic');
  assert.match(form.statusNotice ?? '', /redis:7-alpine/);
});

test('Docker wizard submit cancels in-flight FileReader started before busy so it cannot mutate draft or return to basic', () => {
  const { readers, createReader } = createSyntheticFileReaderPool();
  const controller = createDockerWizardFileImportController(createReader);

  const form = {
    name: 'submitting-app',
    image: 'nginx:1.25',
    step: 'storage' as 'basic' | 'network' | 'storage',
    error: null as string | null,
    statusNotice: null as string | null,
  };

  controller.beginSession();
  // Start reading a file while NOT busy (callbacks are captured with non-busy closure).
  const started = controller.readFile(new Blob(['{}']), {
    onSuccess: (cfg) => {
      form.name = cfg.name;
      form.image = cfg.image;
      form.step = 'basic';
      form.error = null;
      form.statusNotice = `已导入容器 JSON 配置（镜像：${cfg.image}），请核对后提交`;
    },
    onError: (err) => {
      form.error = err;
    },
  });
  assert.equal(started, true);
  assert.equal(readers.length, 1);
  assert.equal(readers[0].aborted, false);

  // Submit begins -> enters busy and aborts/invalidates the in-flight reader.
  controller.setBusy(true);
  assert.equal(readers[0].aborted, true);

  // Even if the in-flight reader fires onload or onerror during busy, it must NOT mutate fields or jump to basic.
  readers[0].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'late-inflight', image: 'httpd:2' }),
  );
  assert.equal(form.name, 'submitting-app');
  assert.equal(form.image, 'nginx:1.25');
  assert.equal(form.step, 'storage');
  assert.equal(form.error, null);
  assert.equal(form.statusNotice, null);

  readers[0].triggerError();
  assert.equal(form.error, null);
  assert.equal(form.step, 'storage');

  // Even after busy ends, the pre-busy reader remains invalidated and cannot overwrite the draft.
  controller.setBusy(false);
  readers[0].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'late-after-busy', image: 'caddy:2' }),
  );
  assert.equal(form.name, 'submitting-app');
  assert.equal(form.image, 'nginx:1.25');
  assert.equal(form.step, 'storage');
  assert.equal(form.statusNotice, null);

  // A new file import initiated after busy ends succeeds normally.
  const nextStarted = controller.readFile(new Blob(['{}']), {
    onSuccess: (cfg) => {
      form.name = cfg.name;
      form.image = cfg.image;
      form.step = 'basic';
      form.error = null;
      form.statusNotice = `已导入容器 JSON 配置（镜像：${cfg.image}），请核对后提交`;
    },
    onError: (err) => {
      form.error = err;
    },
  });
  assert.equal(nextStarted, true);
  assert.equal(readers.length, 2);
  readers[1].triggerLoad(
    JSON.stringify({ kind: 'dockerctl.container-config', name: 'fresh-import', image: 'postgres:16-alpine' }),
  );
  assert.equal(form.name, 'fresh-import');
  assert.equal(form.image, 'postgres:16-alpine');
  assert.equal(form.step, 'basic');
  assert.match(form.statusNotice ?? '', /postgres:16-alpine/);
});
