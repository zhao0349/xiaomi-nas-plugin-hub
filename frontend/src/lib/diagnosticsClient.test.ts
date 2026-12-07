import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { ThemeProvider, ThemeSwitch } from '../components/ThemeProvider.tsx';
import {
  buildDiagnosticsEndpoint,
  formatDiagnosticsBytes,
  serializeDiagnosticsSnapshot,
  type DiagnosticsReport,
} from './diagnosticsClient.ts';

test('buildDiagnosticsEndpoint keeps logs disabled by default and toggles cleanly', () => {
  assert.equal(buildDiagnosticsEndpoint(false), 'api/diagnostics?includeLogs=0');
  assert.equal(buildDiagnosticsEndpoint(true), 'api/diagnostics?includeLogs=1');
});

test('serializeDiagnosticsSnapshot produces deterministic JSON text matching UTF-8 byte count', () => {
  const report: DiagnosticsReport = {
    schemaVersion: 1,
    generatedAt: '2026-04-12T00:00:00Z',
    reviewNotice: 'Sanitized diagnostics test fixture',
    options: { includeLogs: false, windowMinutes: 30, maxBytes: 512 * 1024 },
    truncated: false,
    truncationReasons: [],
    sectionStatus: { host: 'ok', preflight: 'ok', hub: 'ok', plugins: 'ok', logs: 'skipped' },
    host: { kernel: 'Linux 5.15' },
    preflight: { ok: true },
    hub: { version: '0.1.58' },
    plugins: { installedCount: 1 },
    logs: {
      enabled: false,
      windowMinutes: 30,
      unitsQueried: [],
      entries: [],
      droppedUnsafeCount: 0,
      omittedUnits: [],
    },
  };
  assert.equal(report.options.includeLogs, false);
  assert.equal(report.logs.enabled, false);
  assert.equal(report.sectionStatus.logs, 'skipped');

  const snapshot = serializeDiagnosticsSnapshot(report, 'diag-sample.json');
  assert.equal(snapshot.filename, 'diag-sample.json');
  assert.equal(snapshot.text, `${JSON.stringify(report, null, 2)}\n`);
  assert.equal(snapshot.bytes, new TextEncoder().encode(snapshot.text).length);
  assert.equal(snapshot.bytes <= 512 * 1024, true);
  assert.equal(formatDiagnosticsBytes(2048), '2.0 KiB');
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
  assert.ok(appSrc.includes('id="hubMoreMenuBtn"'));
  assert.ok(appSrc.includes('hg-menu-theme-section'));
  assert.ok(appSrc.includes('主题切换'));
  assert.ok(appSrc.includes('id="diagnosticsBtn"') && appSrc.includes('role="menuitem"'));
  assert.ok(appSrc.includes('id="hg-diag-include-logs"') && appSrc.includes('hg-diagnostics-toggle'));
});
