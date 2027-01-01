import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  filterDownloadTasks,
  formatDownloadDeleteNotice,
  formatDownloadOrphanClearNotice,
  formatDownloadOrphanSummary,
  hasActiveDownloadTasks,
  inferDownloadTaskName,
  isDownloadEngineHealthy,
  normalizeDownloadEngineStatusPayload,
  normalizeDownloadOrphanTasks,
  resolveDownloadDeleteModalModel,
  resolveDownloadTaskCardModel,
} from './model.ts';
import { DownloadWorkbench } from '../DownloadWorkbench.tsx';

function assertNoDemoComparisonCopy(html: string, label: string) {
  for (const term of ['真实设备模式', '演示', '伪造', '演练']) {
    assert.ok(!html.includes(term), `${label} live HTML leaked demo-comparison term: ${term}`);
  }
}

test('Download task filter, fault-tolerant name parser, and SSR live isolation', () => {
  const tasks = [
    { id: 't1', name: 'Ubuntu', sizeText: '4G', downloadSpeedText: '2M/s', uploadSpeedText: '0', etaText: '2m', percent: 65, serverConfirmedCompleted: false, status: 'transferring' as const, category: 'downloading' as const, savePath: '/nas/pool0/u10001/data', peersText: '1/2' },
    { id: 't2', name: 'Debian', sizeText: '3G', downloadSpeedText: '0', uploadSpeedText: '0', etaText: '已完成', percent: 100, serverConfirmedCompleted: true, status: 'completed' as const, category: 'completed' as const, savePath: '/nas/pool0/u10001/data', peersText: '0' },
  ];
  assert.equal(filterDownloadTasks(tasks, 'all').length, 2);
  assert.equal(filterDownloadTasks(tasks, 'downloading').length, 1);
  assert.equal(filterDownloadTasks(tasks, 'completed').length, 1);
  assert.equal(inferDownloadTaskName('https://example.org/releases/Ubuntu%2024.04%20100%-ready%ZZ.iso?mirror=cn', 4), 'Ubuntu 24.04 100%-ready%ZZ.iso');
  assert.equal(inferDownloadTaskName('https://example.org/100%-complete%20build%E0%A4%A.tar.gz', 1), '100%-complete build%E0%A4%A.tar.gz');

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
