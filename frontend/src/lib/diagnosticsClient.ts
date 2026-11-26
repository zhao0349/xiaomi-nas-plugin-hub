export interface DiagnosticsSectionStatus {
  host?: string;
  preflight?: string;
  hub?: string;
  plugins?: string;
  logs?: string;
  [key: string]: string | undefined;
}

export interface DiagnosticsReport {
  schemaVersion: number;
  generatedAt: string;
  reviewNotice: string;
  options: {
    includeLogs: boolean;
    windowMinutes: number;
    maxBytes: number;
  };
  truncated: boolean;
  truncationReasons: string[];
  sectionStatus: DiagnosticsSectionStatus;
  host: Record<string, unknown>;
  preflight: Record<string, unknown>;
  hub: Record<string, unknown>;
  plugins: Record<string, unknown>;
  logs: {
    enabled: boolean;
    windowMinutes: number;
    unitsQueried: string[];
    entries: Array<{
      timestamp?: string;
      unit?: string;
      priority?: string;
      message?: string;
    }>;
    droppedUnsafeCount: number;
    omittedUnits: Array<{ unit: string; reason: string }>;
  };
}

export interface DiagnosticsApiResponse {
  ok?: boolean;
  preview?: boolean;
  filename?: string;
  diagnostics?: DiagnosticsReport;
  error?: string;
  errorCode?: string;
}

export interface DiagnosticsSnapshot {
  filename: string;
  report: DiagnosticsReport;
  text: string;
  bytes: number;
}

export function buildDiagnosticsEndpoint(includeLogs: boolean): string {
  return `api/diagnostics?includeLogs=${includeLogs ? '1' : '0'}`;
}

export function serializeDiagnosticsSnapshot(
  report: DiagnosticsReport,
  filename?: string,
): DiagnosticsSnapshot {
  const text = `${JSON.stringify(report, null, 2)}\n`;
  const bytes = new TextEncoder().encode(text).length;
  const resolvedFilename =
    filename && filename.trim()
      ? filename.trim()
      : 'xiaomi-nas-plugin-hub-diagnostics-snapshot.json';
  return {
    filename: resolvedFilename,
    report,
    text,
    bytes,
  };
}

export function formatDiagnosticsBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) {
    return '0 B';
  }
  if (bytes < 1024) {
    return `${Math.round(bytes)} B`;
  }
  return `${(bytes / 1024).toFixed(1)} KiB`;
}

export function createPreviewDiagnosticsReport(includeLogs: boolean): DiagnosticsReport {
  return {
    schemaVersion: 1,
    generatedAt: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z'),
    reviewNotice:
      '本诊断快照仅按允许字段白名单采集摘要（预览模式示例）；实际 NAS 部署后将从宿主机实时只读采集。公开分享前请先预览并复核。',
    options: {
      includeLogs,
      windowMinutes: 60,
      maxBytes: 512 * 1024,
    },
    truncated: false,
    truncationReasons: [],
    sectionStatus: {
      host: 'ok',
      preflight: 'ok',
      hub: 'ok',
      plugins: 'ok',
      logs: includeLogs ? 'skipped_offline' : 'skipped',
    },
    host: {
      architecture: 'preview',
      isolatedRoot: true,
    },
    preflight: {
      ok: true,
      summary: { pass: 5, warn: 0, fail: 0, info: 2 },
      checks: [],
    },
    hub: {
      trustAnchor: { present: false, valid: false, sha256: null, error: null },
      nativeProjectionKeys: [],
    },
    plugins: {
      catalogAvailable: true,
      officialAppCount: 0,
      packages: [],
    },
    logs: {
      enabled: includeLogs,
      windowMinutes: 60,
      unitsQueried: [],
      entries: [],
      droppedUnsafeCount: 0,
      omittedUnits: [],
    },
  };
}
