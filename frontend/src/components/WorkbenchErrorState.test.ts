import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  WorkbenchErrorState,
  resolveWorkbenchViewState,
  type WorkbenchLoadStatus,
} from './WorkbenchErrorState.tsx';
import { DeviceManagerApp } from '../../../adapters/devicemanager/frontend/DeviceManagerApp.tsx';
import { resolveDeviceManagerSummaryValue } from '../../../adapters/devicemanager/frontend/runtime/controller.ts';
import { DownloadWorkbench } from '../workbenches/DownloadWorkbench.tsx';
import {
  normalizeDownloadEngineStatusPayload,
  resolveDownloadEngineBarPresentation,
  resolveDownloadEngineHeaderText,
  resolveDownloadSummaryError,
} from '../workbenches/download/model.ts';
import { DockerWorkbench } from '../../../adapters/dockerctl/frontend/DockerWorkbench.tsx';
import {
  applyMiCloudReadFailure,
  applyMiCloudReadSuccess,
  createEmptyMiCloudReadErrors,
  deriveMiCloudToolbarState,
  getActiveMiCloudReadError,
  resolveMiCloudRetryScope,
} from '../workbenches/micloudbackup/types.ts';
import { NotificationCenterProvider } from './NotificationCenterProvider.tsx';

function withProviders(node: React.ReactElement): string {
  return renderToStaticMarkup(
    React.createElement(NotificationCenterProvider, null, node),
  );
}

describe('WorkbenchErrorState', () => {
  it('renders inline variant with role="alert", .hg-modal-danger-box, and retry button', () => {
    const html = renderToStaticMarkup(
      React.createElement(WorkbenchErrorState, {
        id: 'channelErrorBanner',
        variant: 'inline',
        message: 'Simulated backend failure',
        onRetry: () => {},
        retrying: false,
        testId: 'inline-err',
        retryTestId: 'inline-retry',
      }),
    );
    assert.match(html, /id="channelErrorBanner"/);
    assert.match(html, /role="alert"/);
    assert.match(html, /class="hg-modal-danger-box"/);
    assert.match(html, /Simulated backend failure/);
    assert.match(html, /<button type="button" class="hg-btn hg-btn-glass"/);
    assert.match(html, /data-testid="inline-retry"/);
    assert.match(html, /重试加载/);
    assert.doesNotMatch(html, /disabled=""/);
  });

  it('disables retry button and shows retrying label when retrying is true', () => {
    const html = renderToStaticMarkup(
      React.createElement(WorkbenchErrorState, {
        variant: 'inline',
        message: 'HTTP 500',
        onRetry: () => {},
        retrying: true,
        retryLabel: '重试刷新',
        retryingLabel: '正在刷新…',
      }),
    );
    assert.match(html, /disabled=""/);
    assert.match(html, /正在刷新…/);
    assert.doesNotMatch(html, /重试刷新/);
  });

  it('renders panel variant with .hg-state-panel, title, and .hg-btn-primary', () => {
    const html = renderToStaticMarkup(
      React.createElement(WorkbenchErrorState, {
        variant: 'panel',
        title: '无法读取小米云备份状态',
        message: 'Simulated backend failure',
        onRetry: () => {},
        retrying: false,
        testId: 'panel-err',
      }),
    );
    assert.match(html, /<section[^>]*class="hg-state-panel"[^>]*role="alert"/);
    assert.match(html, /无法读取小米云备份状态/);
    assert.match(html, /Simulated backend failure/);
    assert.match(html, /class="hg-btn hg-btn-primary"/);
  });

  it('renders rich panel variant with icon, description, and single role="alert" danger box', () => {
    const html = renderToStaticMarkup(
      React.createElement(WorkbenchErrorState, {
        variant: 'panel',
        className: 'mcb-card mcb-empty mcb-load-error',
        icon: React.createElement('span', { className: 'test-icon' }, '!'),
        title: '无法读取小米云备份状态',
        description: '未能连接到备份服务，现有账号与任务配置未受影响。请检查服务状态后重试。',
        message: 'Synthetic 503 error',
        onRetry: () => {},
        retrying: false,
        retryLabel: '重新读取',
        retryClassName: 'mcb-load-error-retry',
        testId: 'mcb-error-state',
        messageTestId: 'mcb-load-error-message',
        retryTestId: 'mcb-error-retry-btn',
      }),
    );
    assert.equal((html.match(/role="alert"/g) ?? []).length, 1);
    assert.match(html, /hg-workbench-error-icon/);
    assert.match(html, /无法读取小米云备份状态/);
    assert.match(html, /未能连接到备份服务，现有账号与任务配置未受影响/);
    assert.match(html, /<p role="alert" class="hg-modal-danger-box hg-workbench-error-alert" data-testid="mcb-load-error-message">Synthetic 503 error<\/p>/);
    assert.match(html, /重新读取/);
  });
});

describe('DeviceManagerApp load state and Card 6 summary', () => {
  it('avoids false 运行状态正常 during loading and error states', () => {
    assert.equal(resolveDeviceManagerSummaryValue(null, null, 'loading'), '未获取');
    assert.equal(
      resolveDeviceManagerSummaryValue(null, 'Simulated backend failure', 'error'),
      '遥测暂不可用',
    );
    assert.equal(
      resolveDeviceManagerSummaryValue({ uptimeSec: undefined }, 'HTTP 500', 'error'),
      '遥测暂不可用',
    );
    assert.equal(
      resolveDeviceManagerSummaryValue({ uptimeSec: 3660 }, 'HTTP 500', 'error'),
      '运行 1 小时 1 分',
    );
    assert.equal(
      resolveDeviceManagerSummaryValue({ uptimeSec: 3660 }, null, 'ready'),
      '运行 1 小时 1 分',
    );
  });

  it('renders 未获取 instead of 运行状态正常 before live telemetry arrives', () => {
    const html = renderToStaticMarkup(React.createElement(DeviceManagerApp, {}));
    assert.match(html, /id="sysSummaryValue"[^>]*>未获取</);
    assert.doesNotMatch(html, /运行状态正常/);
  });
});

describe('DownloadWorkbench engine header state machine', () => {
  const sampleRunningEngine = normalizeDownloadEngineStatusPayload(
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
  assert.ok(sampleRunningEngine);

  it('transitions cleanly across loading, error, and ready states based only on engine channel', () => {
    assert.equal(
      resolveDownloadEngineHeaderText(null, null),
      '受管下载引擎 · 正在探测本地容器与网络环境',
    );
    assert.equal(
      resolveDownloadEngineHeaderText(null, 'HTTP 503'),
      '受管下载引擎 · 探测失败',
    );
    assert.equal(
      resolveDownloadEngineHeaderText(sampleRunningEngine, null),
      '受管下载引擎 · 运行中（127.0.0.1:18080）',
    );
    // Marks previously loaded engine snapshot as stale during subsequent refresh error, then clears on recovery
    assert.equal(
      resolveDownloadEngineHeaderText(sampleRunningEngine, 'HTTP 503'),
      '受管下载引擎 · 本次探测失败；上次状态：运行中（127.0.0.1:18080）',
    );
    assert.equal(
      resolveDownloadEngineHeaderText(sampleRunningEngine, null),
      '受管下载引擎 · 运行中（127.0.0.1:18080）',
    );
  });

  it('marks stale running snapshot as 上次状态 (non-green) during error and retry, then restores green on recovery', () => {
    // 1) No snapshot, initial loading
    assert.deepEqual(resolveDownloadEngineBarPresentation(null, null, true), {
      badge: { label: '探测中', tone: 'hg-pill-neutral' },
      title: '受管下载引擎',
      meta: '正在探测本地容器与网络环境',
    });
    // 2) No snapshot, idle
    assert.deepEqual(resolveDownloadEngineBarPresentation(null, null, false), {
      badge: { label: '未探测', tone: 'hg-pill-neutral' },
      title: '受管下载引擎',
      meta: '尚未探测本地容器与网络环境',
    });
    // 3) No snapshot, initial failure
    assert.deepEqual(resolveDownloadEngineBarPresentation(null, 'HTTP 503', false), {
      badge: { label: '探测失败', tone: 'hg-pill-danger' },
      title: '受管下载引擎 · 状态探测失败',
      meta: '',
    });
    // 4) Healthy running snapshot
    assert.deepEqual(resolveDownloadEngineBarPresentation(sampleRunningEngine, null, false), {
      badge: { label: '● 运行中', tone: 'hg-pill-ok' },
      title: '受管下载引擎',
      meta: '127.0.0.1:18080',
    });
    // 5) Stale running snapshot on subsequent 503 failure -> non-green warn pill + 上次状态 meta
    assert.deepEqual(resolveDownloadEngineBarPresentation(sampleRunningEngine, 'HTTP 503', false), {
      badge: { label: '上次：运行中', tone: 'hg-pill-warn' },
      title: '受管下载引擎 · 本次探测失败',
      meta: '上次状态：127.0.0.1:18080',
    });
    // 6) Stale running snapshot while retrying (error preserved until request succeeds) -> stays non-green
    assert.deepEqual(resolveDownloadEngineBarPresentation(sampleRunningEngine, 'HTTP 503', true), {
      badge: { label: '上次：运行中', tone: 'hg-pill-warn' },
      title: '受管下载引擎 · 本次探测失败',
      meta: '上次状态：127.0.0.1:18080',
    });
    // 7) Recovery after 200 clears error -> restores normal green pill and bind meta
    assert.deepEqual(resolveDownloadEngineBarPresentation(sampleRunningEngine, null, false), {
      badge: { label: '● 运行中', tone: 'hg-pill-ok' },
      title: '受管下载引擎',
      meta: '127.0.0.1:18080',
    });
  });

  it('aggregates independent task and engine channel errors for the top summary banner', () => {
    assert.equal(resolveDownloadSummaryError(null, null), null);
    assert.equal(resolveDownloadSummaryError('任务列表 503', null), '任务列表 503');
    assert.equal(resolveDownloadSummaryError(null, '引擎探测 503'), '引擎探测 503');
    assert.equal(
      resolveDownloadSummaryError('任务列表 503', '引擎探测 500'),
      '任务列表 503；引擎探测 500',
    );
    assert.equal(resolveDownloadSummaryError('HTTP 503', 'HTTP 503'), 'HTTP 503');
  });

  it('exposes data-load-status="loading" on initial SSR render', () => {
    const qbHtml = withProviders(
      React.createElement(DownloadWorkbench, { providerId: 'qbittorrent' }),
    );
    assert.match(qbHtml, /data-testid="download-workbench-qbittorrent"/);
    assert.match(qbHtml, /data-load-status="loading"/);
  });
});

describe('DockerWorkbench and MiCloudBackupWorkbench initial load state', () => {
  it('DockerWorkbench tracks explicit loadStatus for loading vs preloaded ready snapshots', () => {
    const loadingHtml = withProviders(React.createElement(DockerWorkbench, {}));
    assert.match(loadingHtml, /data-testid="docker-workbench"/);
    assert.match(loadingHtml, /data-load-status="loading"/);
  });

  it('resolveWorkbenchViewState handles loading, initial error panel, ready, and refresh error with stale data', () => {
    const initial: WorkbenchLoadStatus = 'loading';
    assert.deepEqual(
      resolveWorkbenchViewState(initial, false, '', '无法读取小米云备份状态'),
      { kind: 'loading' },
    );
    assert.deepEqual(
      resolveWorkbenchViewState('error', false, 'Simulated backend failure', '无法读取小米云备份状态'),
      { kind: 'error-panel', message: 'Simulated backend failure' },
    );
    assert.deepEqual(
      resolveWorkbenchViewState('error', false, '', '无法读取小米云备份状态'),
      { kind: 'error-panel', message: '无法读取小米云备份状态' },
    );
    assert.deepEqual(
      resolveWorkbenchViewState('ready', true, '', '无法读取小米云备份状态'),
      { kind: 'ready', inlineError: null },
    );
    assert.deepEqual(
      resolveWorkbenchViewState('error', true, '刷新备份任务失败', '无法读取小米云备份状态'),
      { kind: 'ready', inlineError: '刷新备份任务失败' },
    );
  });

  it('deriveMiCloudToolbarState keeps toolbar neutral and hides counts when unloaded, and distinguishes real zero accounts when loaded', () => {
    assert.deepEqual(deriveMiCloudToolbarState(null), {
      showTabCounts: false,
      canManageTasks: false,
      canCreateTask: false,
      canAddAccount: false,
      taskPrimaryCtaMode: 'create_task',
      taskPrimaryCtaLabel: '新建备份任务',
    });

    assert.deepEqual(
      deriveMiCloudToolbarState({ accounts: [], tasks: [], recentRuns: [] }),
      {
        showTabCounts: true,
        canManageTasks: false,
        canCreateTask: true,
        canAddAccount: true,
        taskPrimaryCtaMode: 'add_account_first',
        taskPrimaryCtaLabel: '先添加小米账号',
      },
    );

    assert.deepEqual(
      deriveMiCloudToolbarState({
        accounts: [{ accountId: 'acct-1' } as never],
        tasks: [],
        recentRuns: [],
      }),
      {
        showTabCounts: true,
        canManageTasks: false,
        canCreateTask: true,
        canAddAccount: true,
        taskPrimaryCtaMode: 'create_task',
        taskPrimaryCtaLabel: '新建备份任务',
      },
    );

    assert.deepEqual(
      deriveMiCloudToolbarState({
        accounts: [{ accountId: 'acct-1' } as never],
        tasks: [{ id: 'task-1' } as never],
        recentRuns: [{ runId: 'run-1' } as never],
      }),
      {
        showTabCounts: true,
        canManageTasks: true,
        canCreateTask: true,
        canAddAccount: true,
        taskPrimaryCtaMode: 'create_task',
        taskPrimaryCtaLabel: '新建备份任务',
      },
    );
  });

  it('scopes MiCloud read errors so partial tab success only clears its own error while full state clears all', () => {
    let errors = createEmptyMiCloudReadErrors();

    // state 503 -> partial tasks 200 must keep state 503 active
    errors = applyMiCloudReadFailure(errors, 'state', 'state 503');
    errors = applyMiCloudReadSuccess(errors, 'tasks');
    assert.deepEqual(getActiveMiCloudReadError(errors), {
      scope: 'state',
      message: 'state 503',
    });

    // accounts 503 -> partial tasks 200 must keep accounts 503 active
    errors = applyMiCloudReadFailure(errors, 'accounts', 'accounts 503');
    assert.deepEqual(getActiveMiCloudReadError(errors), {
      scope: 'accounts',
      message: 'accounts 503',
    });
    errors = applyMiCloudReadSuccess(errors, 'tasks');
    assert.deepEqual(getActiveMiCloudReadError(errors), {
      scope: 'accounts',
      message: 'accounts 503',
    });

    // accounts 200 clears accounts error and falls back to unresolved state 503
    errors = applyMiCloudReadSuccess(errors, 'accounts');
    assert.deepEqual(getActiveMiCloudReadError(errors), {
      scope: 'state',
      message: 'state 503',
    });

    // full state 200 clears all remaining errors
    errors = applyMiCloudReadSuccess(errors, 'state');
    assert.equal(getActiveMiCloudReadError(errors), null);
  });

  it('resolveMiCloudRetryScope retries full state for state/cross-tab errors and tab endpoint for same-tab errors', () => {
    assert.equal(resolveMiCloudRetryScope({ scope: 'state', message: '503' }, 'tasks', false), 'state');
    assert.equal(resolveMiCloudRetryScope({ scope: 'state', message: '503' }, 'tasks', true), 'state');
    assert.equal(resolveMiCloudRetryScope({ scope: 'tasks', message: '503' }, 'tasks', true), 'tasks');
    assert.equal(resolveMiCloudRetryScope({ scope: 'tasks', message: '503' }, 'accounts', true), 'state');
    assert.equal(resolveMiCloudRetryScope({ scope: 'accounts', message: '503' }, 'accounts', true), 'accounts');
    assert.equal(resolveMiCloudRetryScope({ scope: 'accounts', message: '503' }, 'tasks', true), 'state');
    assert.equal(resolveMiCloudRetryScope({ scope: 'accounts', message: '503' }, 'runs', true), 'state');
  });
});
