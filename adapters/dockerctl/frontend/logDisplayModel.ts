import type { SegmentedOption } from '../../../frontend/src/components/SegmentedControl';

export type DockerLogTailOption = '100' | '200' | '500';
export const DEFAULT_DOCKER_LOG_TAIL: DockerLogTailOption = '200';
export const DOCKER_LOG_TAIL_OPTIONS: ReadonlyArray<SegmentedOption> = [
  { id: '100', label: '100 行', testId: 'docker-logs-tail-100' },
  { id: '200', label: '200 行', testId: 'docker-logs-tail-200' },
  { id: '500', label: '500 行', testId: 'docker-logs-tail-500' },
];

export const DOCKER_LOG_MAX_LINES = 2000;
export const DOCKER_LOG_POLL_INTERVAL_MS = 2000;
export const DOCKER_LOG_MAX_CONSECUTIVE_ERRORS = 3;

export function buildDockerLogsApiPath(
  containerId: string,
  options: {
    tail: DockerLogTailOption;
    timestamps?: boolean;
    since?: string | null;
  },
): string {
  const params = new URLSearchParams();
  params.set('id', containerId);
  params.set('tail', options.tail);
  if (options.timestamps) {
    params.set('timestamps', '1');
  }
  const cleanedSince = options.since?.trim();
  if (cleanedSince) {
    params.set('since', cleanedSince);
  }
  return `/api/containers/logs?${params.toString()}`;
}

export function splitDockerLogLines(text: string): string[] {
  if (!text || !text.trim()) {
    return [];
  }
  return text.replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
}

export interface DockerLogTimestamp {
  raw: string;
  epochSec: number;
  nanos: number;
}

export interface ParsedDockerLogLine {
  raw: string;
  timestamp: DockerLogTimestamp | null;
  message: string;
}

const DOCKER_LOG_TIMESTAMP_RE =
  /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})(?: (.*))?$/;

export function parseDockerLogLine(raw: string): ParsedDockerLogLine {
  const match = DOCKER_LOG_TIMESTAMP_RE.exec(raw);
  if (!match) {
    return { raw, timestamp: null, message: raw };
  }
  const epochMs = Date.parse(`${match[1]}${match[3]}`);
  if (!Number.isFinite(epochMs)) {
    return { raw, timestamp: null, message: raw };
  }
  const frac = match[2] ?? '';
  const timestampRaw = `${match[1]}${frac ? `.${frac}` : ''}${match[3]}`;
  return {
    raw,
    timestamp: {
      raw: timestampRaw,
      epochSec: Math.floor(epochMs / 1000),
      nanos: frac ? Number.parseInt(frac.padEnd(9, '0'), 10) : 0,
    },
    message: match[4] ?? '',
  };
}

function compareDockerLogTimestamps(a: DockerLogTimestamp, b: DockerLogTimestamp): number {
  if (a.epochSec !== b.epochSec) {
    return a.epochSec - b.epochSec;
  }
  return a.nanos - b.nanos;
}

export function formatDockerLogLineForDisplay(raw: string, showTimestamps: boolean): string {
  if (showTimestamps) {
    return raw;
  }
  return parseDockerLogLine(raw).message;
}

export function formatDockerLogLines(
  lines: readonly string[],
  showTimestamps: boolean,
): string[] {
  if (showTimestamps) {
    return [...lines];
  }
  return lines.map((line) => formatDockerLogLineForDisplay(line, false));
}

export interface DockerLogAppendOptions {
  maxLines?: number;
  tailLimit?: number;
}

export interface DockerLogAppendResult {
  lines: string[];
  appendedCount: number;
  mayHaveMissedLines: boolean;
}

export function appendDockerLogLinesDetailed(
  existing: readonly string[],
  incomingText: string,
  options: DockerLogAppendOptions = {},
): DockerLogAppendResult {
  const cap = Math.max(1, Math.floor(options.maxLines ?? DOCKER_LOG_MAX_LINES));
  const tailLimit =
    typeof options.tailLimit === 'number' && Number.isFinite(options.tailLimit) && options.tailLimit > 0
      ? Math.floor(options.tailLimit)
      : null;
  const incoming = splitDockerLogLines(incomingText);
  if (incoming.length === 0) {
    return {
      lines: existing.length > cap ? existing.slice(existing.length - cap) : [...existing],
      appendedCount: 0,
      mayHaveMissedLines: false,
    };
  }
  if (existing.length === 0) {
    const sliced = incoming.length > cap ? incoming.slice(incoming.length - cap) : [...incoming];
    return {
      lines: sliced,
      appendedCount: incoming.length,
      mayHaveMissedLines: tailLimit !== null && incoming.length >= tailLimit,
    };
  }

  const parsedExisting = existing.map(parseDockerLogLine);
  const parsedIncoming = incoming.map(parseDockerLogLine);
  let maxExistingTs: DockerLogTimestamp | null = null;
  for (const entry of parsedExisting) {
    if (
      entry.timestamp !== null &&
      (maxExistingTs === null || compareDockerLogTimestamps(entry.timestamp, maxExistingTs) > 0)
    ) {
      maxExistingTs = entry.timestamp;
    }
  }
  const firstIncomingTs = parsedIncoming.find((entry) => entry.timestamp !== null)?.timestamp ?? null;

  if (maxExistingTs !== null && firstIncomingTs !== null) {
    const boundaryCounts = new Map<string, number>();
    for (const entry of parsedExisting) {
      if (
        entry.timestamp !== null &&
        compareDockerLogTimestamps(entry.timestamp, maxExistingTs) === 0
      ) {
        boundaryCounts.set(entry.message, (boundaryCounts.get(entry.message) ?? 0) + 1);
      }
    }

    const toAppend: string[] = [];
    let lastDecisionKept = true;
    for (const entry of parsedIncoming) {
      if (entry.timestamp === null) {
        if (lastDecisionKept) {
          toAppend.push(entry.raw);
        }
        continue;
      }
      const cmp = compareDockerLogTimestamps(entry.timestamp, maxExistingTs);
      if (cmp < 0) {
        lastDecisionKept = false;
        continue;
      }
      if (cmp === 0) {
        const remaining = boundaryCounts.get(entry.message) ?? 0;
        if (remaining > 0) {
          boundaryCounts.set(entry.message, remaining - 1);
          lastDecisionKept = false;
          continue;
        }
      }
      toAppend.push(entry.raw);
      lastDecisionKept = true;
    }

    const mayHaveMissedLines =
      tailLimit !== null &&
      incoming.length >= tailLimit &&
      compareDockerLogTimestamps(firstIncomingTs, maxExistingTs) >= 0;
    const merged = [...existing, ...toAppend];
    return {
      lines: merged.length > cap ? merged.slice(merged.length - cap) : merged,
      appendedCount: toAppend.length,
      mayHaveMissedLines,
    };
  }

  let overlap = 0;
  const maxCheck = Math.min(existing.length, incoming.length);
  for (let k = maxCheck; k >= 1; k -= 1) {
    let matched = true;
    for (let i = 0; i < k; i += 1) {
      if (existing[existing.length - k + i] !== incoming[i]) {
        matched = false;
        break;
      }
    }
    if (matched) {
      overlap = k;
      break;
    }
  }
  const toAppend = overlap > 0 ? incoming.slice(overlap) : incoming;
  const mayHaveMissedLines =
    tailLimit !== null && incoming.length >= tailLimit && overlap === 0;
  const merged = [...existing, ...toAppend];
  return {
    lines: merged.length > cap ? merged.slice(merged.length - cap) : merged,
    appendedCount: toAppend.length,
    mayHaveMissedLines,
  };
}

export function appendDockerLogLines(
  existing: readonly string[],
  incomingText: string,
  maxLines: number = DOCKER_LOG_MAX_LINES,
): string[] {
  return appendDockerLogLinesDetailed(existing, incomingText, { maxLines }).lines;
}

export interface DockerLogsSessionState {
  lines: string[];
  error: string | null;
  truncated: boolean;
  possibleGap: boolean;
}

export const EMPTY_DOCKER_LOGS_SESSION_STATE: DockerLogsSessionState = {
  lines: [],
  error: null,
  truncated: false,
  possibleGap: false,
};

export function applyDockerLogsPollSuccess(
  prev: DockerLogsSessionState,
  payload: {
    logs?: string;
    truncated?: boolean;
  },
  options: DockerLogAppendOptions = {},
): DockerLogsSessionState {
  const rawLogs = typeof payload.logs === 'string' ? payload.logs : '';
  const truncated = prev.truncated || Boolean(payload.truncated);
  if (!rawLogs.trim()) {
    return {
      lines: prev.lines,
      error: null,
      truncated,
      possibleGap: prev.possibleGap,
    };
  }
  const merged = appendDockerLogLinesDetailed(prev.lines, rawLogs, options);
  return {
    lines: merged.lines,
    error: null,
    truncated,
    possibleGap: prev.possibleGap || merged.mayHaveMissedLines,
  };
}

export function canExportDockerLogs(state: {
  loading: boolean;
  error: string | null;
  filteredLineCount: number;
}): boolean {
  return !state.loading && state.error === null && state.filteredLineCount > 0;
}

export interface DockerLogFilterResult {
  lines: string[];
  matchCount: number;
  totalCount: number;
  hasQuery: boolean;
}

export function filterDockerLogLines(
  lines: readonly string[],
  query: string,
): DockerLogFilterResult {
  const normalized = query.trim().toLowerCase();
  if (!normalized) {
    return {
      lines: [...lines],
      matchCount: lines.length,
      totalCount: lines.length,
      hasQuery: false,
    };
  }
  const matched = lines.filter((line) => line.toLowerCase().includes(normalized));
  return {
    lines: matched,
    matchCount: matched.length,
    totalCount: lines.length,
    hasQuery: true,
  };
}

export function formatDockerLogFilename(
  containerName: string,
  date: Date = new Date(),
): string {
  const raw = String(containerName ?? '')
    .trim()
    .replace(/^\/+/, '')
    .replace(/[^a-zA-Z0-9._-]+/g, '-')
    .replace(/-{2,}/g, '-')
    .replace(/^[._-]+|[._-]+$/g, '')
    .slice(0, 64);
  const safeName = raw || 'container';
  const pad2 = (n: number) => String(n).padStart(2, '0');
  const validDate = Number.isNaN(date.getTime()) ? new Date(0) : date;
  const stamp = [
    validDate.getUTCFullYear(),
    pad2(validDate.getUTCMonth() + 1),
    pad2(validDate.getUTCDate()),
  ].join('') + '-' + [
    pad2(validDate.getUTCHours()),
    pad2(validDate.getUTCMinutes()),
    pad2(validDate.getUTCSeconds()),
  ].join('');
  return `${safeName}-${stamp}.log`;
}
