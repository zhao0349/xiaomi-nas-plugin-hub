import test from 'node:test';
import assert from 'node:assert/strict';
import {
  computeSettledDownloadUris,
  executeBatchDownloadSubmission,
  executeBulkDownloadActionBatches,
  filterAndSortDownloadTasks,
  mergeUnconfirmedDownloadItems,
  parseBatchDownloadUris,
  parseDownloadSizeBytes,
  reconcileUnconfirmedDownloadItemsAfterRefresh,
  recordConfirmedTaskIdsOnUnconfirmedItems,
  removeSettledDownloadUrisFromInput,
  searchDownloadTasks,
  sortDownloadTasks,
  type UnconfirmedDownloadSubmitItem,
} from './batchModel.ts';
import {
  createInitialDownloadSpeedStatus,
  hourGridToScheduleWindows,
  mergeDownloadSpeedStatusSnapshot,
  normalizeDownloadSpeedSchedule,
  scheduleWindowsToHourGrid,
} from './speedScheduleModel.ts';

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
