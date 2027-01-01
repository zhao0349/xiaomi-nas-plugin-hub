import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { WorkbenchListState } from '../components/WorkbenchListState.tsx';
import type { WorkbenchLoadStatus } from '../components/WorkbenchErrorState.tsx';
import {
  resolveDownloadEngineBarPresentation,
  resolveDownloadSummaryError,
  runDownloadLiveStatusFetch,
} from './DownloadWorkbench.tsx';
import {
  normalizeDownloadEngineStatusPayload,
  type DownloadManagedEngineSnapshot,
} from '../lib/pluginWorkbenches.ts';

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (err: unknown) => void;
}

function createDeferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (err: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flushMicrotasks(): Promise<void> {
  for (let i = 0; i < 6; i += 1) {
    await Promise.resolve();
  }
}

function renderDownloadListState(state: {
  loadingTaskList: boolean;
  liveLoaded: boolean;
  tasks: string[];
}): string {
  return renderToStaticMarkup(
    React.createElement(
      WorkbenchListState,
      {
        isLoading: state.loadingTaskList,
        isLoaded: state.liveLoaded,
        isEmpty: state.tasks.length === 0,
        loadingText: '正在读取下载引擎任务列表…',
        errorText: '尚未获取到下载引擎任务列表，请刷新重试。',
        emptyText: '当前筛选条件下暂无下载任务。',
        testId: 'download-live-empty-state',
      },
      state.tasks.map((id) => React.createElement('div', { key: id, 'data-testid': `row-${id}` }, id)),
    ),
  );
}

test('DownloadWorkbench fetch shows connected empty state immediately when tasks resolve empty before delayed engine status', async () => {
  const statusDeferred = createDeferred<{ ok: boolean; tasks: string[] }>();
  const engineDeferred = createDeferred<{ ok: boolean; running: boolean }>();

  const request = new AbortController();
  let currentRequest: AbortController | null = request;
  let loadingStatus = true;
  let loadingTaskList = true;
  let liveLoaded = false;
  let tasks: string[] = [];
  let engineResolved = false;

  const fetchPromise = runDownloadLiveStatusFetch({
    request,
    isCurrentRequest: () => currentRequest === request,
    isMounted: () => true,
    fetchStatus: () => statusDeferred.promise,
    fetchEngine: () => engineDeferred.promise,
    onStatusResolved: (res) => {
      if (!res.ok) return false;
      tasks = res.tasks;
      liveLoaded = true;
      return true;
    },
    onTaskListSettled: () => {
      loadingTaskList = false;
    },
    onEngineResolved: (res) => {
      engineResolved = res.ok;
    },
    onAllSettled: () => {
      currentRequest = null;
      loadingStatus = false;
    },
  });

  // While both requests are in-flight, task list is in loading state
  const beforeHtml = renderDownloadListState({ loadingTaskList, liveLoaded, tasks });
  assert.ok(beforeHtml.includes('正在读取下载引擎任务列表…'));
  assert.ok(beforeHtml.includes('role="status"'));
  assert.ok(beforeHtml.includes('aria-busy="true"'));

  // Tasks return 200 empty while engine is still delayed
  statusDeferred.resolve({ ok: true, tasks: [] });
  await flushMicrotasks();

  assert.equal(loadingTaskList, false);
  assert.equal(liveLoaded, true);
  assert.equal(loadingStatus, true);
  assert.equal(engineResolved, false);

  const midHtml = renderDownloadListState({ loadingTaskList, liveLoaded, tasks });
  assert.ok(midHtml.includes('当前筛选条件下暂无下载任务。'));
  assert.ok(!midHtml.includes('正在读取下载引擎任务列表…'));
  assert.ok(!midHtml.includes('aria-busy="true"'));

  // Engine finishes later
  engineDeferred.resolve({ ok: true, running: true });
  const ok = await fetchPromise;
  assert.equal(ok, true);
  assert.equal(engineResolved, true);
  assert.equal(loadingStatus, false);
  assert.equal(loadingTaskList, false);
});

test('DownloadWorkbench fetch stays in loading state when engine finishes before delayed tasks status', async () => {
  const statusDeferred = createDeferred<{ ok: boolean; tasks: string[] }>();
  const engineDeferred = createDeferred<{ ok: boolean; running: boolean }>();

  const request = new AbortController();
  let currentRequest: AbortController | null = request;
  let loadingStatus = true;
  let loadingTaskList = true;
  let liveLoaded = false;
  let tasks: string[] = [];
  let engineResolved = false;

  const fetchPromise = runDownloadLiveStatusFetch({
    request,
    isCurrentRequest: () => currentRequest === request,
    isMounted: () => true,
    fetchStatus: () => statusDeferred.promise,
    fetchEngine: () => engineDeferred.promise,
    onStatusResolved: (res) => {
      if (!res.ok) return false;
      tasks = res.tasks;
      liveLoaded = true;
      return true;
    },
    onTaskListSettled: () => {
      loadingTaskList = false;
    },
    onEngineResolved: (res) => {
      engineResolved = res.ok;
    },
    onAllSettled: () => {
      currentRequest = null;
      loadingStatus = false;
    },
  });

  // Engine finishes first while tasks request is still pending
  engineDeferred.resolve({ ok: true, running: true });
  await flushMicrotasks();

  assert.equal(engineResolved, true);
  assert.equal(loadingTaskList, true);
  assert.equal(loadingStatus, true);
  assert.equal(liveLoaded, false);

  const midHtml = renderDownloadListState({ loadingTaskList, liveLoaded, tasks });
  assert.ok(midHtml.includes('正在读取下载引擎任务列表…'));
  assert.ok(midHtml.includes('role="status"'));
  assert.ok(midHtml.includes('aria-busy="true"'));
  assert.ok(!midHtml.includes('当前筛选条件下暂无下载任务。'));
  assert.ok(!midHtml.includes('尚未获取到下载引擎任务列表'));

  // Tasks eventually resolve empty
  statusDeferred.resolve({ ok: true, tasks: [] });
  const ok = await fetchPromise;
  assert.equal(ok, true);
  assert.equal(engineResolved, true);
  assert.equal(loadingTaskList, false);
  assert.equal(loadingStatus, false);

  const finalHtml = renderDownloadListState({ loadingTaskList, liveLoaded, tasks });
  assert.ok(finalHtml.includes('当前筛选条件下暂无下载任务。'));
  assert.ok(!finalHtml.includes('正在读取下载引擎任务列表…'));
});

test('DownloadWorkbench refresh preserves existing non-empty task rows and ignores superseded requests', async () => {
  const firstStatus = createDeferred<{ ok: boolean; tasks: string[] }>();
  const firstEngine = createDeferred<{ ok: boolean }>();
  const secondStatus = createDeferred<{ ok: boolean; tasks: string[] }>();
  const secondEngine = createDeferred<{ ok: boolean }>();

  let currentRequest: AbortController | null = null;
  let loadingStatus = false;
  let loadingTaskList = false;
  let liveLoaded = true;
  let tasks: string[] = ['existing-task-1'];

  const startFetch = (
    statusP: Promise<{ ok: boolean; tasks: string[] }>,
    engineP: Promise<{ ok: boolean }>,
  ) => {
    currentRequest?.abort();
    const request = new AbortController();
    currentRequest = request;
    loadingStatus = true;
    loadingTaskList = true;
    return runDownloadLiveStatusFetch({
      request,
      isCurrentRequest: () => currentRequest === request,
      isMounted: () => true,
      fetchStatus: () => statusP,
      fetchEngine: () => engineP,
      onStatusResolved: (res) => {
        if (!res.ok) return false;
        tasks = res.tasks;
        liveLoaded = true;
        return true;
      },
      onTaskListSettled: () => {
        loadingTaskList = false;
      },
      onEngineResolved: () => {},
      onAllSettled: () => {
        currentRequest = null;
        loadingStatus = false;
      },
    });
  };

  const p1 = startFetch(firstStatus.promise, firstEngine.promise);
  // Existing rows remain rendered while refreshing
  const refreshHtml = renderDownloadListState({ loadingTaskList, liveLoaded, tasks });
  assert.ok(refreshHtml.includes('data-testid="row-existing-task-1"'));
  assert.ok(!refreshHtml.includes('正在读取下载引擎任务列表…'));

  // Supersede first request with a second request
  const p2 = startFetch(secondStatus.promise, secondEngine.promise);

  // First (aborted/superseded) status settles; must NOT drop loadingTaskList for p2
  firstStatus.resolve({ ok: true, tasks: [] });
  firstEngine.resolve({ ok: true });
  assert.equal(await p1, false);
  assert.equal(loadingTaskList, true);
  assert.equal(loadingStatus, true);
  assert.deepEqual(tasks, ['existing-task-1']);

  // Second request completes
  secondStatus.resolve({ ok: true, tasks: ['existing-task-1', 'new-task-2'] });
  await flushMicrotasks();
  assert.equal(loadingTaskList, false);
  assert.equal(loadingStatus, true);

  secondEngine.resolve({ ok: true });
  assert.equal(await p2, true);
  assert.equal(loadingStatus, false);

  const afterHtml = renderDownloadListState({ loadingTaskList, liveLoaded, tasks });
  assert.ok(afterHtml.includes('data-testid="row-existing-task-1"'));
  assert.ok(afterHtml.includes('data-testid="row-new-task-2"'));
});

test('DownloadWorkbench fetch applies engine 200 independently when tasks return 503 (both arrival orders)', async () => {
  for (const engineFirst of [true, false]) {
    const statusDeferred = createDeferred<{ ok: boolean; status: number; tasks: string[] }>();
    const engineDeferred = createDeferred<{ ok: boolean; running: boolean }>();

    const request = new AbortController();
    let currentRequest: AbortController | null = request;
    let loadingStatus = true;
    let loadingTaskList = true;
    let liveLoaded = false;
    let tasks: string[] = [];
    let engineRunning: boolean | null = null;

    const fetchPromise = runDownloadLiveStatusFetch({
      request,
      isCurrentRequest: () => currentRequest === request,
      isMounted: () => true,
      fetchStatus: () => statusDeferred.promise,
      fetchEngine: () => engineDeferred.promise,
      onStatusResolved: (res) => {
        if (!res.ok) return false;
        tasks = res.tasks;
        liveLoaded = true;
        return true;
      },
      onTaskListSettled: () => {
        loadingTaskList = false;
      },
      onEngineResolved: (res) => {
        if (res.ok) {
          engineRunning = res.running;
        }
      },
      onAllSettled: () => {
        currentRequest = null;
        loadingStatus = false;
      },
    });

    if (engineFirst) {
      // Engine returns 200 running before tasks 503
      engineDeferred.resolve({ ok: true, running: true });
      await flushMicrotasks();

      assert.equal(engineRunning, true);
      assert.equal(loadingTaskList, true);
      assert.equal(loadingStatus, true);
      assert.equal(request.signal.aborted, false);

      // Tasks subsequently fail with 503
      statusDeferred.resolve({ ok: false, status: 503, tasks: [] });
    } else {
      // Tasks fail with 503 first; must NOT abort independent engine fetch
      statusDeferred.resolve({ ok: false, status: 503, tasks: [] });
      await flushMicrotasks();

      assert.equal(request.signal.aborted, false);
      assert.equal(loadingTaskList, false);
      assert.equal(liveLoaded, false);
      assert.equal(loadingStatus, true);
      assert.equal(engineRunning, null);

      const midHtml = renderDownloadListState({ loadingTaskList, liveLoaded, tasks });
      assert.ok(midHtml.includes('尚未获取到下载引擎任务列表，请刷新重试。'));
      assert.ok(!midHtml.includes('正在读取下载引擎任务列表…'));

      // Engine subsequently returns 200 running
      engineDeferred.resolve({ ok: true, running: true });
    }

    const ok = await fetchPromise;
    assert.equal(ok, false);
    assert.equal(request.signal.aborted, false);
    assert.equal(engineRunning, true);
    assert.equal(loadingTaskList, false);
    assert.equal(liveLoaded, false);
    assert.equal(loadingStatus, false);

    const finalHtml = renderDownloadListState({ loadingTaskList, liveLoaded, tasks });
    assert.ok(finalHtml.includes('尚未获取到下载引擎任务列表，请刷新重试。'));
  }
});

test('DownloadWorkbench fetch applies tasks 200 independently when engine returns 503', async () => {
  const statusDeferred = createDeferred<{ ok: boolean; tasks: string[] }>();
  const engineDeferred = createDeferred<{ ok: boolean; status: number }>();

  const request = new AbortController();
  let currentRequest: AbortController | null = request;
  let loadingStatus = true;
  let loadingTaskList = true;
  let liveLoaded = false;
  let tasks: string[] = [];
  let engineHandled = false;

  const fetchPromise = runDownloadLiveStatusFetch({
    request,
    isCurrentRequest: () => currentRequest === request,
    isMounted: () => true,
    fetchStatus: () => statusDeferred.promise,
    fetchEngine: () => engineDeferred.promise,
    onStatusResolved: (res) => {
      if (!res.ok) return false;
      tasks = res.tasks;
      liveLoaded = true;
      return true;
    },
    onTaskListSettled: () => {
      loadingTaskList = false;
    },
    onEngineResolved: () => {
      engineHandled = true;
    },
    onAllSettled: () => {
      currentRequest = null;
      loadingStatus = false;
    },
  });

  // Engine fails with 503 first while tasks request is still pending
  engineDeferred.resolve({ ok: false, status: 503 });
  await flushMicrotasks();

  assert.equal(engineHandled, true);
  assert.equal(request.signal.aborted, false);
  assert.equal(loadingTaskList, true);
  assert.equal(loadingStatus, true);

  // Tasks return 200 empty
  statusDeferred.resolve({ ok: true, tasks: [] });
  const ok = await fetchPromise;

  assert.equal(ok, true);
  assert.equal(request.signal.aborted, false);
  assert.equal(liveLoaded, true);
  assert.equal(loadingTaskList, false);
  assert.equal(loadingStatus, false);

  const finalHtml = renderDownloadListState({ loadingTaskList, liveLoaded, tasks });
  assert.ok(finalHtml.includes('当前筛选条件下暂无下载任务。'));
  assert.ok(!finalHtml.includes('尚未获取到下载引擎任务列表'));
});

test('DownloadWorkbench per-source error clearing, onSummary loadStatus, stale snapshot marking, and single retry recovery', async () => {
  const runningSnapshot = normalizeDownloadEngineStatusPayload(
    {
      providerId: 'qbittorrent',
      managedEngine: {
        containerName: 'xmhub-qbittorrent',
        exists: true,
        running: true,
        status: 'running',
        loopbackBind: '127.0.0.1:18080',
      },
      diskSpace: {
        freeMiB: 20480,
        minRequiredMiB: 512,
        sufficient: true,
      },
    },
    'qbittorrent',
  );
  assert.ok(runningSnapshot);

  let currentRequest: AbortController | null = null;
  let loadingStatus = false;
  let loadingTaskList = false;
  let liveLoaded = true;
  let loadStatus: WorkbenchLoadStatus = 'ready';
  let tasks: string[] = ['task-existing'];
  let engineSnapshot: DownloadManagedEngineSnapshot | null = runningSnapshot;
  let statusLoadError: string | null = null;
  let engineLoadError: string | null = null;

  const startSession = (
    statusP: Promise<{ ok: boolean; tasks?: string[]; error?: string }>,
    engineP: Promise<{ ok: boolean; snapshot?: DownloadManagedEngineSnapshot; error?: string }>,
  ) => {
    currentRequest?.abort();
    const request = new AbortController();
    currentRequest = request;
    loadingStatus = true;
    loadingTaskList = true;
    // Do NOT clear statusLoadError / engineLoadError before the actual source succeeds
    return runDownloadLiveStatusFetch({
      request,
      isCurrentRequest: () => currentRequest === request,
      isMounted: () => true,
      fetchStatus: () => statusP,
      fetchEngine: () => engineP,
      onStatusResolved: (res) => {
        if (!res.ok) {
          statusLoadError = res.error ?? 'tasks 503';
          return false;
        }
        tasks = res.tasks ?? [];
        liveLoaded = true;
        statusLoadError = null;
        return true;
      },
      onTaskListSettled: () => {
        loadingTaskList = false;
      },
      onEngineResolved: (res) => {
        if (!res.ok || !res.snapshot) {
          engineLoadError = res.error ?? 'engine 503';
          return false;
        }
        engineSnapshot = res.snapshot;
        engineLoadError = null;
        return true;
      },
      onSummary: ({ statusOk, engineOk }) => {
        loadStatus = statusOk && engineOk ? 'ready' : 'error';
      },
      onAllSettled: () => {
        currentRequest = null;
        loadingStatus = false;
      },
    });
  };

  // 1) Engine 503 + Tasks 200 -> tasks preserved & no status error, engine marked stale non-green, loadStatus='error'
  const s1Status = createDeferred<{ ok: boolean; tasks?: string[]; error?: string }>();
  const s1Engine = createDeferred<{ ok: boolean; snapshot?: DownloadManagedEngineSnapshot; error?: string }>();
  const p1 = startSession(s1Status.promise, s1Engine.promise);
  s1Engine.resolve({ ok: false, error: 'engine 503' });
  s1Status.resolve({ ok: true, tasks: ['task-existing', 'task-2'] });
  assert.equal(await p1, true);
  assert.equal(statusLoadError, null);
  assert.equal(engineLoadError, 'engine 503');
  assert.equal(loadStatus, 'error');
  assert.deepEqual(tasks, ['task-existing', 'task-2']);
  assert.equal(resolveDownloadSummaryError(statusLoadError, engineLoadError), 'engine 503');

  const staleBar = resolveDownloadEngineBarPresentation(engineSnapshot, engineLoadError, loadingStatus);
  assert.equal(staleBar.badge.tone, 'hg-pill-warn');
  assert.equal(staleBar.badge.label, '上次：运行中');
  assert.equal(staleBar.meta, '上次状态：127.0.0.1:18080');

  // 2) Single retry: while in-flight, engineLoadError stays set (no green running pill flash)
  const s2Status = createDeferred<{ ok: boolean; tasks?: string[]; error?: string }>();
  const s2Engine = createDeferred<{ ok: boolean; snapshot?: DownloadManagedEngineSnapshot; error?: string }>();
  const p2 = startSession(s2Status.promise, s2Engine.promise);
  assert.equal(engineLoadError, 'engine 503');
  const retryingBar = resolveDownloadEngineBarPresentation(engineSnapshot, engineLoadError, loadingStatus);
  assert.equal(retryingBar.badge.tone, 'hg-pill-warn');
  assert.equal(retryingBar.badge.label, '上次：运行中');

  // Retry succeeds -> clears engineLoadError, restores green pill and loadStatus='ready'
  s2Status.resolve({ ok: true, tasks: ['task-existing', 'task-2'] });
  s2Engine.resolve({ ok: true, snapshot: runningSnapshot });
  assert.equal(await p2, true);
  assert.equal(statusLoadError, null);
  assert.equal(engineLoadError, null);
  assert.equal(loadStatus, 'ready');
  const recoveredBar = resolveDownloadEngineBarPresentation(engineSnapshot, engineLoadError, loadingStatus);
  assert.equal(recoveredBar.badge.tone, 'hg-pill-ok');
  assert.equal(recoveredBar.badge.label, '● 运行中');

  // 3) Reverse: Engine 200 + Tasks 503 -> existing rows preserved, loadStatus='error', single retry recovers
  const s3Status = createDeferred<{ ok: boolean; tasks?: string[]; error?: string }>();
  const s3Engine = createDeferred<{ ok: boolean; snapshot?: DownloadManagedEngineSnapshot; error?: string }>();
  const p3 = startSession(s3Status.promise, s3Engine.promise);
  s3Engine.resolve({ ok: true, snapshot: runningSnapshot });
  s3Status.resolve({ ok: false, error: 'tasks 503' });
  assert.equal(await p3, false);
  assert.equal(statusLoadError, 'tasks 503');
  assert.equal(engineLoadError, null);
  assert.equal(loadStatus, 'error');
  assert.deepEqual(tasks, ['task-existing', 'task-2']);
  const keptRowsHtml = renderDownloadListState({ loadingTaskList, liveLoaded, tasks });
  assert.ok(keptRowsHtml.includes('data-testid="row-task-existing"'));

  const s4Status = createDeferred<{ ok: boolean; tasks?: string[]; error?: string }>();
  const s4Engine = createDeferred<{ ok: boolean; snapshot?: DownloadManagedEngineSnapshot; error?: string }>();
  const p4 = startSession(s4Status.promise, s4Engine.promise);
  // Error stays visible while retrying
  assert.equal(statusLoadError, 'tasks 503');
  s4Status.resolve({ ok: true, tasks: ['task-existing', 'task-2', 'task-3'] });
  s4Engine.resolve({ ok: true, snapshot: runningSnapshot });
  assert.equal(await p4, true);
  assert.equal(statusLoadError, null);
  assert.equal(loadStatus, 'ready');
  assert.deepEqual(tasks, ['task-existing', 'task-2', 'task-3']);
});

test('DownloadWorkbench late old Promise finally and summary never overwrite a newer session or missing-context abort', async () => {
  const s1Status = createDeferred<{ ok: boolean }>();
  const s1Engine = createDeferred<{ ok: boolean }>();
  const s2Status = createDeferred<{ ok: boolean }>();
  const s2Engine = createDeferred<{ ok: boolean }>();

  let currentRequest: AbortController | null = null;
  let loadingStatus = false;
  let loadingTaskList = false;
  let loadStatus: WorkbenchLoadStatus = 'loading';
  let summaryCalls = 0;
  let allSettledCalls = 0;

  const start = (statusP: Promise<{ ok: boolean }>, engineP: Promise<{ ok: boolean }>) => {
    currentRequest?.abort();
    const request = new AbortController();
    currentRequest = request;
    loadingStatus = true;
    loadingTaskList = true;
    return runDownloadLiveStatusFetch({
      request,
      isCurrentRequest: () => currentRequest === request,
      isMounted: () => true,
      fetchStatus: () => statusP,
      fetchEngine: () => engineP,
      onStatusResolved: (res) => res.ok,
      onTaskListSettled: () => {
        loadingTaskList = false;
      },
      onEngineResolved: (res) => res.ok,
      onSummary: ({ statusOk, engineOk }) => {
        summaryCalls += 1;
        loadStatus = statusOk && engineOk ? 'ready' : 'error';
      },
      onAllSettled: () => {
        allSettledCalls += 1;
        currentRequest = null;
        loadingStatus = false;
      },
    });
  };

  const abortActive = () => {
    currentRequest?.abort();
    currentRequest = null;
  };

  // Start session 1, then supersede with session 2
  const p1 = start(s1Status.promise, s1Engine.promise);
  const p2 = start(s2Status.promise, s2Engine.promise);

  // Late failure from session 1 must NOT invoke onSummary or onAllSettled or touch session 2 loading flags
  s1Status.reject(new Error('late network error'));
  s1Engine.reject(new Error('late engine error'));
  assert.equal(await p1, false);
  assert.equal(summaryCalls, 0);
  assert.equal(allSettledCalls, 0);
  assert.equal(loadingStatus, true);
  assert.equal(loadingTaskList, true);
  assert.equal(loadStatus, 'loading');

  // Now simulate missing runtime context aborting session 2
  abortActive();
  loadingStatus = false;
  loadingTaskList = false;
  loadStatus = 'error';

  // Late success from session 2 must NOT overwrite missing-context error state
  s2Status.resolve({ ok: true });
  s2Engine.resolve({ ok: true });
  assert.equal(await p2, false);
  assert.equal(summaryCalls, 0);
  assert.equal(allSettledCalls, 0);
  assert.equal(loadStatus, 'error');
  assert.equal(loadingStatus, false);
  assert.equal(loadingTaskList, false);
});
