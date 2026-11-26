import assert from 'node:assert/strict';
import test from 'node:test';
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
