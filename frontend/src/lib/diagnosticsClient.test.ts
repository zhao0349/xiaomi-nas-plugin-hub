import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { DiagnosticsModal } from '../components/DiagnosticsModal.tsx';
import { ThemeProvider, ThemeSwitch } from '../components/ThemeProvider.tsx';
import {
  buildDiagnosticsDownloadEndpoint,
  buildDiagnosticsEndpoint,
  formatDiagnosticsBytes,
  serializeDiagnosticsSnapshot,
  summarizeDiagnosticsReport,
  type DiagnosticsReport,
} from './diagnosticsClient.ts';

function buildSampleReport(overrides: Partial<DiagnosticsReport> = {}): DiagnosticsReport {
  return {
    schemaVersion: 2,
    generatedAt: '2026-12-09T08:00:00Z',
    reviewNotice: 'Sanitized diagnostics test fixture',
    options: { includeLogs: false, windowMinutes: 60, maxBytes: 512 * 1024 },
    truncated: false,
    truncationReasons: [],
    sectionStatus: { host: 'ok', preflight: 'ok', hub: 'ok', plugins: 'ok', logs: 'skipped' },
    host: {
      architecture: 'aarch64',
      kernel: '6.6.35-yocto-standard',
      uptimeSec: 7200,
      memory: { totalBytes: 3911 * 1024 * 1024, availableBytes: 1800 * 1024 * 1024 },
      dataDisk: { totalBytes: 4 * 1024 ** 3, freeBytes: 2 * 1024 ** 3 },
      tmpDisk: { totalBytes: 1024 ** 3, freeBytes: 900 * 1024 ** 2 },
      pool0Mounted: true,
    },
    preflight: { ok: true, summary: { pass: 8, warn: 0, fail: 0, info: 0 }, checks: [] },
    hub: {
      version: '1.3.4',
      developerMode: { state: 'DISABLED', enabled: false, enabledAtMs: null, expiresAtMs: null },
      update: { status: 'idle', latestVersion: null, message: null },
      marketSources: [
        {
          id: 'official',
          name: '内置第一方源',
          url: 'https://example.invalid/catalog.json',
          fingerprint: 'abcd',
          enabled: true,
          cachePresent: true,
          cacheVerified: true,
          cachedGeneratedAt: 1765000000,
          cachedPackageCount: 10,
        },
      ],
      recentOperations: [],
      services: {
        hub: {
          unit: 'xiaomi-plugin-hub.service',
          loadState: 'loaded',
          activeState: 'active',
          subState: 'running',
          result: 'success',
          execMainStatus: 0,
          nRestarts: 0,
          memoryCurrentBytes: 20 * 1024 * 1024,
        },
      },
      dependencyServices: {
        nginx: {
          unit: 'nginx.service',
          loadState: 'loaded',
          activeState: 'active',
          subState: 'running',
          result: 'success',
          execMainStatus: 0,
          nRestarts: 0,
          memoryCurrentBytes: 10 * 1024 * 1024,
        },
      },
    },
    plugins: {
      catalogAvailable: true,
      installedCount: 1,
      unhealthyCount: 0,
      packages: [
        {
          id: 'nvr',
          name: '摄像头录像',
          status: 'installed',
          managed: true,
          catalogVersion: '0.1.1',
          installedVersion: '0.1.1',
          nativeProjected: true,
          nativeProjectionKey: 'xmhubnvr',
          service: 'xiaomi-nvr.service',
          serviceStatus: {
            unit: 'xiaomi-nvr.service',
            loadState: 'loaded',
            activeState: 'active',
            subState: 'running',
            result: 'success',
            execMainStatus: 0,
            nRestarts: 0,
            memoryCurrentBytes: 50 * 1024 * 1024,
          },
          healthz: {
            status: 'ok',
            reachable: true,
            httpStatus: 200,
            latencyMs: 3,
            deferUpdate: false,
            deferReason: null,
            error: null,
          },
        },
      ],
    },
    logs: {
      enabled: false,
      windowMinutes: 60,
      unitsQueried: [],
      entries: [],
      persistentFilesRead: [],
      persistentEntries: [],
      persistentOmittedFiles: [],
      droppedUnsafeCount: 0,
      omittedUnits: [],
    },
    ...overrides,
  };
}

test('buildDiagnosticsEndpoint keeps logs disabled by default and formats windowMinutes cleanly', () => {
  assert.equal(buildDiagnosticsEndpoint(false), 'api/diagnostics?includeLogs=0');
  assert.equal(buildDiagnosticsEndpoint(true), 'api/diagnostics?includeLogs=1');
  assert.equal(buildDiagnosticsEndpoint(true, 180), 'api/diagnostics?includeLogs=1&windowMinutes=180');
  assert.equal(buildDiagnosticsEndpoint(false, 15), 'api/diagnostics?includeLogs=0&windowMinutes=15');
  assert.equal(buildDiagnosticsEndpoint(true, 999), 'api/diagnostics?includeLogs=1&windowMinutes=180');
  assert.equal(buildDiagnosticsDownloadEndpoint(false), 'api/diagnostics/download?includeLogs=0');
  assert.equal(buildDiagnosticsDownloadEndpoint(true, 180), 'api/diagnostics/download?includeLogs=1&windowMinutes=180');
});

test('serializeDiagnosticsSnapshot produces deterministic JSON text matching UTF-8 byte count', () => {
  const report = buildSampleReport();
  const snapshot = serializeDiagnosticsSnapshot(report, 'diag-sample.json', {
    androidNormalDownload: false,
    windowsMicroApp: false,
    browserHttp: true,
  });
  assert.equal(snapshot.filename, 'diag-sample.json');
  assert.deepEqual(snapshot.downloadBridge, {
    androidNormalDownload: false,
    windowsMicroApp: false,
    browserHttp: true,
  });
  assert.equal(snapshot.text, `${JSON.stringify(report, null, 2)}\n`);
  assert.equal(snapshot.bytes, new TextEncoder().encode(snapshot.text).length);
  assert.equal(snapshot.bytes <= 512 * 1024, true);
  assert.equal(formatDiagnosticsBytes(2048), '2.0 KiB');
});

test('summarizeDiagnosticsReport reports healthy state and surfaces service, healthz, operation, and pause anomalies', () => {
  const healthy = summarizeDiagnosticsReport(buildSampleReport());
  assert.equal(healthy.overallTone, 'ok');
  assert.equal(healthy.issueCount, 0);
  assert.equal(healthy.hubVersion, '1.3.4');
  assert.equal(healthy.installedPluginCount, 1);
  assert.equal(healthy.pool0Mounted, true);

  const degradedReport = buildSampleReport({
    hub: {
      ...buildSampleReport().hub,
      developerMode: { state: 'ENABLED', enabled: true, enabledAtMs: 1000, expiresAtMs: null },
      update: { status: 'available', latestVersion: '1.3.5', message: null },
      autoUpdate: {
        autoUpdateHub: true,
        autoUpdatePlugins: true,
        includeThirdPartySources: false,
        learning: false,
        sampleHours: 50,
        lastCheckAt: 1000,
        nextCheckAt: 2000,
        pausedCount: 1,
        pausedTargets: [
          {
            targetKey: 'plugin:nvr',
            targetName: '摄像头录像',
            version: '0.1.2',
            count: 3,
            errorCode: 'PLUGIN_INCOMPATIBLE',
            reason: '需要更新 Hub',
            pausedAt: 1500,
          },
        ],
        historyCount: 0,
        recentHistory: [],
      },
      recentOperations: [
        {
          operationId: 'op-fail',
          kind: 'plugin_install',
          target: 'songloft',
          operationStatus: 'failed',
          stage: 'installing',
          errorCode: 'DISK_FULL',
          error: '空间不足',
          errorStatus: 507,
          startedAtMs: 1000,
          updatedAtMs: 1200,
          finishedAtMs: 1200,
        },
      ],
      services: {
        hub: {
          unit: 'xiaomi-plugin-hub.service',
          loadState: 'loaded',
          activeState: 'active',
          subState: 'running',
          result: 'success',
          execMainStatus: 0,
          nRestarts: 0,
          memoryCurrentBytes: 20 * 1024 * 1024,
        },
      },
    },
    plugins: {
      catalogAvailable: true,
      installedCount: 1,
      unhealthyCount: 1,
      packages: [
        {
          id: 'nvr',
          name: '摄像头录像',
          status: 'installed',
          managed: true,
          catalogVersion: '0.1.1',
          installedVersion: '0.1.1',
          nativeProjected: false,
          nativeProjectionKey: null,
          service: 'xiaomi-nvr.service',
          serviceStatus: {
            unit: 'xiaomi-nvr.service',
            loadState: 'loaded',
            activeState: 'failed',
            subState: 'failed',
            result: 'exit-code',
            execMainStatus: 209,
            nRestarts: 2,
            memoryCurrentBytes: null,
          },
          healthz: {
            status: 'socket_missing',
            reachable: false,
            httpStatus: null,
            latencyMs: null,
            deferUpdate: null,
            deferReason: null,
            error: null,
          },
        },
      ],
    },
  });

  const degraded = summarizeDiagnosticsReport(degradedReport);
  assert.equal(degraded.overallTone, 'danger');
  assert.equal(degraded.developerModeEnabled, true);
  assert.equal(degraded.unhealthyPluginCount, 1);
  assert.ok(degraded.highlights.some((h) => h.category === '服务异常' && h.detail.includes('exit=209')));
  assert.ok(degraded.highlights.some((h) => h.category === '探活异常' && h.detail.includes('socket_missing')));
  assert.ok(degraded.highlights.some((h) => h.category === '任务失败' && h.detail.includes('DISK_FULL')));
  assert.ok(degraded.highlights.some((h) => h.category === '自动更新熔断' && h.detail.includes('需要更新 Hub')));
});

test('summarizeDiagnosticsReport hides a failed operation once the same target later succeeds', () => {
  const op = (operationId: string, target: string, operationStatus: string, startedAtMs: number) => ({
    operationId,
    kind: 'plugin_install',
    target,
    operationStatus,
    stage: operationStatus,
    errorCode: operationStatus === 'failed' ? 'PLUGIN_DOWNLOAD_FAILED' : null,
    error: null,
    errorStatus: null,
    startedAtMs,
    updatedAtMs: startedAtMs + 10,
    finishedAtMs: startedAtMs + 10,
  });
  const base = buildSampleReport();
  const summary = summarizeDiagnosticsReport(
    buildSampleReport({
      hub: {
        ...base.hub,
        recentOperations: [
          op('op-retry-ok', 'dockerctl', 'succeeded', 3000),
          op('op-stale-ok', 'webdav', 'succeeded', 500),
          op('op-webdav-fail', 'webdav', 'failed', 1500),
          op('op-docker-fail', 'dockerctl', 'failed', 1000),
        ],
      },
    }),
  );
  const failures = summary.highlights.filter((h) => h.category === '任务失败');
  assert.deepEqual(failures.map((h) => h.title), ['plugin_install · webdav']);
});

test('DiagnosticsModal renders required DOM contract, summary card, window controls, and raw JSON preview', () => {
  const report = buildSampleReport();
  const snapshot = serializeDiagnosticsSnapshot(report, 'diag-sample.json');
  const html = renderToStaticMarkup(
    React.createElement(DiagnosticsModal, {
      includeLogs: true,
      windowMinutes: 180,
      loading: false,
      error: null,
      downloadNotice: { tone: 'info', text: '客户端已响应下载请求' },
      snapshot,
      onToggleIncludeLogs: () => {},
      onChangeWindowMinutes: () => {},
      onRefresh: () => {},
    }),
  );

  assert.ok(html.includes('data-testid="hg-diagnostics-modal"'));
  assert.ok(html.includes('data-testid="hg-diagnostics-download-notice"'));
  assert.ok(html.includes('客户端已响应下载请求'));
  assert.ok(html.includes('id="hg-diag-include-logs"'));
  assert.ok(html.includes('hg-diagnostics-toggle'));
  assert.ok(html.includes('data-testid="hg-diagnostics-summary"'));
  assert.ok(html.includes('data-testid="hg-diagnostics-preview"'));
  assert.ok(html.includes('data-testid="hg-diag-window-180"'));
  assert.ok(html.includes('Hub v1.3.4'));
  assert.ok(html.includes('Schema v2'));
  assert.ok(html.includes('跨重启关键日志'));

  const withPersistent = buildSampleReport({
    logs: {
      enabled: true,
      windowMinutes: 60,
      unitsQueried: ['xiaomi-plugin-hub.service'],
      entries: [],
      persistentFilesRead: ['hub.log'],
      persistentEntries: [
        {
          timestamp: '2026-12-10T03:00:00Z',
          service: 'hub',
          level: 'INFO',
          priority: '6',
          file: 'hub.log',
          message: 'event=service_started',
        },
      ],
      persistentOmittedFiles: [],
      droppedUnsafeCount: 0,
      omittedUnits: [],
    },
  });
  const persistentSnap = serializeDiagnosticsSnapshot(withPersistent);
  assert.ok(persistentSnap.text.includes('"persistentEntries"'));
  assert.ok(persistentSnap.text.includes('"persistentFilesRead"'));
});

test('ThemeSwitch renders compact icon-only controls and Hub overflow menu houses theme/diagnostics/logout', () => {
  const markup = renderToStaticMarkup(
    React.createElement(ThemeProvider, null, React.createElement(ThemeSwitch, { className: 'hg-menu-theme-switch' })),
  );
  assert.ok(!markup.includes('hg-theme-btn-text'));
  assert.ok(!markup.includes('跟随系统</span'));
  assert.ok(markup.includes('aria-label="切换至跟随系统主题"'));
  assert.ok(markup.includes('aria-label="切换至浅色主题"'));
  assert.ok(markup.includes('aria-label="切换至深色主题"'));

  const curDir = path.dirname(fileURLToPath(import.meta.url));
  const appSrc = fs.readFileSync(path.resolve(curDir, '../App.tsx'), 'utf8');
  const modalSrc = fs.readFileSync(path.resolve(curDir, '../components/DiagnosticsModal.tsx'), 'utf8');
  assert.ok(appSrc.includes('id="hubMoreMenuBtn"'));
  assert.ok(appSrc.includes('hg-menu-theme-section'));
  assert.ok(appSrc.includes('主题切换'));
  assert.ok(appSrc.includes('id="diagnosticsBtn"') && appSrc.includes('role="menuitem"'));
  assert.ok(modalSrc.includes('id="hg-diag-include-logs"') && modalSrc.includes('hg-diagnostics-toggle'));
});
