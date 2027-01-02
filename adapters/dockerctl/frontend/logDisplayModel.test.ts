import test from 'node:test';
import assert from 'node:assert/strict';

import {
  DEFAULT_DOCKER_LOG_TAIL,
  DOCKER_LOG_MAX_LINES,
  DOCKER_LOG_TAIL_OPTIONS,
  appendDockerLogLines,
  appendDockerLogLinesDetailed,
  applyDockerLogsPollSuccess,
  buildDockerLogsApiPath,
  canExportDockerLogs,
  filterDockerLogLines,
  formatDockerLogFilename,
  formatDockerLogLines,
} from './logDisplayModel';

test('Docker container log API path, filtering, incremental append deduplication, capping, and filename formatting', () => {
  assert.equal(DEFAULT_DOCKER_LOG_TAIL, '200');
  assert.deepEqual(DOCKER_LOG_TAIL_OPTIONS.map((opt) => opt.id), ['100', '200', '500']);
  assert.equal(DOCKER_LOG_MAX_LINES, 2000);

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
});
