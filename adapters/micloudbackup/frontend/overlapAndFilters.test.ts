import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  classifyBatchRetryFailedResponse,
  classifyRunStatusBucket,
  deriveAccountFilterState,
  filterRunsByAccount,
  filterRunsByStatus,
  filterTasksByAccount,
  formatBatchTaskActionToast,
  invertTaskSelection,
  normalizeRunHistoryLimit,
  pruneTaskSelection,
  resolveBatchTaskStatusMeta,
  resolveBatchToolbarMode,
  shouldAllowRunMessageExpand,
  toggleTaskSelection,
} from './filters.ts';
import {
  computeDirectoryConflicts,
  computeIntraTaskPrivateConflict,
  computeTaskOverlaps,
  formatOverlapLabelPreview,
  normalizeLogicalPath,
  pathsOverlap,
} from './overlap.ts';
import { isPrivateDirectoryNotEmptyMessage } from './taskModalOptions.ts';
import {
  dirPresetLabel,
  formatCompactTimestamp,
  formatIsoTimestamp,
  formatRecorderCategoriesSummary,
  formatTimestamp,
  realtimeStatusMeta,
  recorderCategoryLabel,
  taskTypeLabel,
  triggerLabel,
  type MiCloudAccountSummary,
  type MiCloudRunRecord,
  type MiCloudTaskSummary,
} from './types.ts';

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
  const { TaskRunStatus } = await import('./TaskRunStatus');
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
  assert.equal(
    formatBatchTaskActionToast('retry_failed', { succeeded: 1, skippedActive: 0, failed: 0 }),
    '已将 1 个任务加入失败项重试队列',
  );
  assert.equal(
    formatBatchTaskActionToast('retry_failed', {
      succeeded: 1,
      skippedActive: 1,
      failed: 0,
      skippedNoFailed: 2,
      skippedRebuildPending: 1,
    }),
    '已将 1 个任务加入失败项重试队列，1 个已在运行或排队中，2 个无失败项已跳过，1 个待完成重建已跳过',
  );
  assert.equal(
    formatBatchTaskActionToast('retry_failed', {
      succeeded: 0,
      skippedActive: 0,
      failed: 0,
      skippedNoFailed: 2,
    }),
    '2 个无失败项已跳过',
  );

  assert.deepEqual(
    resolveBatchTaskStatusMeta({ runtimeState: 'idle', lastRunStatus: 'succeeded', failedCount: 1 }),
    { label: '上次运行成功', tone: 'warning' },
  );
  assert.deepEqual(
    resolveBatchTaskStatusMeta({ runtimeState: 'idle', lastRunStatus: 'succeeded', failedCount: 0 }),
    { label: '成功', tone: 'success' },
  );
  assert.deepEqual(
    resolveBatchTaskStatusMeta({ runtimeState: 'running', lastRunStatus: 'succeeded', failedCount: 2 }),
    { label: '运行中', tone: 'primary' },
  );
  assert.deepEqual(
    resolveBatchTaskStatusMeta({ runtimeState: 'idle', lastRunStatus: 'partial', failedCount: 1 }),
    { label: '部分失败', tone: 'warning' },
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

  const narrowToolbarMetrics = {
    fullLeftWidth: 280,
    compactLeftWidth: 159,
    fullRightWidth: 310,
    compactRightWidth: 159,
    minGap: 8,
  };
  assert.equal(resolveBatchToolbarMode(348, narrowToolbarMetrics), 'collapse-both');
  assert.equal(resolveBatchToolbarMode(326, narrowToolbarMetrics), 'collapse-both');
  assert.equal(resolveBatchToolbarMode(325, narrowToolbarMetrics), 'stack-compact');
  assert.equal(resolveBatchToolbarMode(278, narrowToolbarMetrics), 'stack-compact');

  assert.deepEqual(
    classifyBatchRetryFailedResponse({ queued: true, mode: 'retry_failed' }),
    { outcome: 'queued' },
  );
  assert.deepEqual(
    classifyBatchRetryFailedResponse({
      queued: false,
      skipped: true,
      rebuildPending: true,
      reason: 'rebuild_pending',
      mode: 'retry_failed',
    }),
    { outcome: 'skipped_rebuild_pending' },
  );
  assert.deepEqual(
    classifyBatchRetryFailedResponse({ queued: false, alreadyRunning: true }),
    { outcome: 'skipped_active' },
  );
  assert.deepEqual(
    classifyBatchRetryFailedResponse({ queued: false, alreadyQueued: true }),
    { outcome: 'skipped_active' },
  );
  assert.equal(
    classifyBatchRetryFailedResponse({ queued: true, mode: 'rebuild_sync' }).outcome,
    'failed',
  );
  assert.equal(
    classifyBatchRetryFailedResponse({ queued: true }).outcome,
    'failed',
  );
  assert.equal(
    classifyBatchRetryFailedResponse({ mode: 'retry_failed' }).outcome,
    'failed',
  );
  assert.equal(
    classifyBatchRetryFailedResponse({}).outcome,
    'failed',
  );
  assert.equal(
    classifyBatchRetryFailedResponse({ queued: false }).outcome,
    'failed',
  );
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
