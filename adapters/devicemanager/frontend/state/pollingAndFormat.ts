import { formatByteSize } from '../../../../frontend/src/lib/byteFormat';

export type PollingChannel = 'live' | 'details';

export interface PollingChannelState {
  latestIssuedSeq: number;
  latestAcceptedSeq: number;
  inFlightSeq: number | null;
  invalidatedSeq: number;
}

export interface PollingSequenceState {
  live: PollingChannelState;
  details: PollingChannelState;
}

export function createPollingSequenceTracker(): PollingSequenceState {
  return {
    live: {
      latestIssuedSeq: 0,
      latestAcceptedSeq: 0,
      inFlightSeq: null,
      invalidatedSeq: 0,
    },
    details: {
      latestIssuedSeq: 0,
      latestAcceptedSeq: 0,
      inFlightSeq: null,
      invalidatedSeq: 0,
    },
  };
}

/**
 * Checks whether a periodic poll can be started on `channel` without overlapping
 * an already in-flight request (per-channel backpressure).
 */
export function canStartChannelPoll(
  state: PollingSequenceState,
  channel: PollingChannel,
): boolean {
  return state[channel].inFlightSeq === null;
}

export function issueChannelRequest(
  state: PollingSequenceState,
  channel: PollingChannel,
): { nextState: PollingSequenceState; requestSeq: number } {
  const current = state[channel];
  const requestSeq = current.latestIssuedSeq + 1;
  return {
    requestSeq,
    nextState: {
      ...state,
      [channel]: {
        ...current,
        latestIssuedSeq: requestSeq,
        inFlightSeq: requestSeq,
      },
    },
  };
}

/**
 * Validates whether an incoming polling response should be applied.
 * Per SECURITY_ARCHITECTURE.md §3.4 & UI_UX_DESIGN.md §7.2:
 * - Uses strictly monotonic per-channel request sequence IDs (`responseSeq > latestAcceptedSeq`)
 *   so out-of-order responses never overwrite newer accepted state, regardless of NTP/clock rollback.
 * - Rejects responses invalidated by a concurrent mutation (`responseSeq <= invalidatedSeq`).
 * - Does not discard an older in-flight response merely because a newer request was issued before
 *   any newer response has been accepted, preventing polling starvation when latency > interval.
 */
export function acceptChannelResponse(
  state: PollingSequenceState,
  channel: PollingChannel,
  responseSeq: number,
): { accepted: boolean; nextState: PollingSequenceState } {
  const current = state[channel];
  if (
    responseSeq <= 0 ||
    responseSeq > current.latestIssuedSeq ||
    responseSeq <= current.latestAcceptedSeq ||
    responseSeq <= current.invalidatedSeq
  ) {
    return {
      accepted: false,
      nextState:
        current.inFlightSeq === responseSeq
          ? {
              ...state,
              [channel]: {
                ...current,
                inFlightSeq: null,
              },
            }
          : state,
    };
  }
  return {
    accepted: true,
    nextState: {
      ...state,
      [channel]: {
        ...current,
        latestAcceptedSeq: responseSeq,
        inFlightSeq: current.inFlightSeq === responseSeq ? null : current.inFlightSeq,
      },
    },
  };
}

/**
 * Marks a channel request as settled (cleaning up inFlightSeq on completion or failure).
 */
export function completeChannelRequest(
  state: PollingSequenceState,
  channel: PollingChannel,
  requestSeq: number,
): PollingSequenceState {
  const current = state[channel];
  if (current.inFlightSeq !== requestSeq) {
    return state;
  }
  return {
    ...state,
    [channel]: {
      ...current,
      inFlightSeq: null,
    },
  };
}

/**
 * Invalidates all currently issued/in-flight GET requests on `channel` (e.g., when
 * a POST mutation such as `/api/ups/policy` is submitted or succeeds) so that an earlier
 * in-flight GET snapshot can never overwrite the newer mutation state.
 */
export function invalidateChannelInFlight(
  state: PollingSequenceState,
  channel: PollingChannel,
): PollingSequenceState {
  const current = state[channel];
  const floor = Math.max(current.latestAcceptedSeq, current.latestIssuedSeq);
  return {
    ...state,
    [channel]: {
      ...current,
      latestAcceptedSeq: floor,
      invalidatedSeq: floor,
      inFlightSeq: null,
    },
  };
}

/**
 * Returns true only if `requestSeq` is still the latest active request on `channel`
 * and has not been superseded by a newer accepted response or invalidated by a mutation.
 */
export function shouldReportChannelError(
  state: PollingSequenceState,
  channel: PollingChannel,
  requestSeq: number,
): boolean {
  const current = state[channel];
  return (
    requestSeq === current.latestIssuedSeq &&
    requestSeq > current.latestAcceptedSeq &&
    requestSeq > current.invalidatedSeq
  );
}

export function clampPercent(value: number | null | undefined): number {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return 0;
  }
  return Math.max(0, Math.min(100, Number(value)));
}

export function formatBytes(bytes: number | null | undefined): string {
  return formatByteSize(bytes, {
    units: ['B', 'KB', 'MB', 'GB', 'TB', 'PB'],
    invalidFallback: '不可用',
    negativeHandling: 'clamp',
    decimals: (_value, unitIndex) => (unitIndex >= 3 ? 2 : 1),
  });
}

export function formatRateBps(bps: number | null | undefined): string {
  if (typeof bps !== 'number' || !Number.isFinite(bps)) {
    return '不可用';
  }
  return `${formatBytes(bps)}/s`;
}

export function formatUptimeZh(uptimeSec: number | null | undefined): string {
  if (uptimeSec === null || uptimeSec === undefined || Number.isNaN(Number(uptimeSec))) {
    return '不可用';
  }
  const total = Math.max(0, Math.floor(Number(uptimeSec)));
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const mins = Math.floor((total % 3600) / 60);
  if (days > 0) {
    return `${days} 天 ${hours} 小时 ${mins} 分`;
  }
  if (hours > 0) {
    return `${hours} 小时 ${mins} 分`;
  }
  return `${mins} 分钟`;
}

export function formatDurationMmSs(sec: number | null | undefined): string {
  if (sec === null || sec === undefined || Number.isNaN(Number(sec))) {
    return '00 分 00 秒';
  }
  const clean = Math.max(0, Math.floor(Number(sec)));
  const mm = String(Math.floor(clean / 60)).padStart(2, '0');
  const ss = String(clean % 60).padStart(2, '0');
  return `${mm} 分 ${ss} 秒`;
}

export function formatWallClockTime(
  ms: number | null | undefined,
  includeSeconds = true,
): string {
  if (ms === null || ms === undefined || Number.isNaN(Number(ms)) || Number(ms) <= 0) {
    return includeSeconds ? '--:--:--' : '--:--';
  }
  const dt = new Date(Number(ms));
  const hh = String(dt.getHours()).padStart(2, '0');
  const mm = String(dt.getMinutes()).padStart(2, '0');
  if (!includeSeconds) {
    return `${hh}:${mm}`;
  }
  const ss = String(dt.getSeconds()).padStart(2, '0');
  return `${hh}:${mm}:${ss}`;
}

export function formatRemainingDurationZh(sec: number | null | undefined): string {
  if (sec === null || sec === undefined || !Number.isFinite(Number(sec))) {
    return '估算中';
  }
  const clean = Math.max(0, Math.floor(Number(sec)));
  if (clean < 60) {
    return `约 ${clean} 秒`;
  }
  const hours = Math.floor(clean / 3600);
  const mins = Math.ceil((clean % 3600) / 60);
  if (hours > 0) {
    return `约 ${hours} 小时 ${mins} 分钟`;
  }
  return `约 ${mins} 分钟`;
}
