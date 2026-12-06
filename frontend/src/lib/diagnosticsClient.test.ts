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
  createPreviewDiagnosticsReport,
  formatDiagnosticsBytes,
  serializeDiagnosticsSnapshot,
} from './diagnosticsClient.ts';

test('buildDiagnosticsEndpoint keeps logs disabled by default and toggles cleanly', () => {
  assert.equal(buildDiagnosticsEndpoint(false), 'api/diagnostics?includeLogs=0');
  assert.equal(buildDiagnosticsEndpoint(true), 'api/diagnostics?includeLogs=1');
});

test('serializeDiagnosticsSnapshot produces deterministic preview text matching UTF-8 byte count', () => {
  const report = createPreviewDiagnosticsReport(false);
  assert.equal(report.options.includeLogs, false);
  assert.equal(report.logs.enabled, false);
  assert.equal(report.sectionStatus.logs, 'skipped');

  const snapshot = serializeDiagnosticsSnapshot(report, 'diag-preview.json');
  assert.equal(snapshot.filename, 'diag-preview.json');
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
