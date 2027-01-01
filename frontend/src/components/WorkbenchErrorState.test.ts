import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  WorkbenchErrorState,
  resolveWorkbenchViewState,
  type WorkbenchLoadStatus,
} from './WorkbenchErrorState.tsx';
import {
  DeviceManagerApp,
  resolveDeviceManagerSummaryValue,
} from '../DeviceManagerApp.tsx';
import {
  DownloadWorkbench,
  resolveDownloadEngineHeaderText,
  resolveDownloadSummaryError,
} from '../workbenches/DownloadWorkbench.tsx';
import { DockerWorkbench } from '../workbenches/DockerWorkbench.tsx';
import { NotificationCenterProvider } from './NotificationCenterProvider.tsx';
import { normalizeDownloadEngineStatusPayload } from '../lib/pluginWorkbenches.ts';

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
});
