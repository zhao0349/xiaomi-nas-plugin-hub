import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { WorkbenchListState } from '../components/WorkbenchListState.tsx';
import { runDownloadLiveStatusFetch } from './DownloadWorkbench.tsx';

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
