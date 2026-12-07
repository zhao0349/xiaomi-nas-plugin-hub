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
