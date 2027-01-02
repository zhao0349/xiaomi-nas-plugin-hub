import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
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
} from './VerifyModal.tsx';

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

test('VerifyModal renders 返回原任务 footer button before 关闭 only when onLocateTask is provided', async () => {
  const { VerifyModal } = await import('./VerifyModal');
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

test('resolveVerifyModalTriggerElementId prefers stable locate button after runs-sourced submit so delayed refresh unmount keeps focus off BODY', async () => {
  const { resolveVerifyModalTriggerElementId } = await import('./runRecovery');
  const { restoreFailedModalFallbackFocus } = await import('./FailedItemsModal');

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
  } = await import('./runRecovery');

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
