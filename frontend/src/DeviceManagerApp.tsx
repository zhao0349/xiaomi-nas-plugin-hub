import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import {
  acceptChannelResponse,
  canStartChannelPoll,
  completeChannelRequest,
  createDefaultAlertRules,
  createDefaultSmartSchedule,
  createPollingSequenceTracker,
  deriveDockerContainerModel,
  deriveDockerHeaderLabel,
  deriveDrivesHeaderLabel,
  deriveSmartDriveModel,
  deriveUpsPanelModel,
  formatBytes,
  formatRateBps,
  formatRemainingDurationZh,
  formatUptimeZh,
  formatWallClockTime,
  invalidateChannelInFlight,
  issueChannelRequest,
  mergeHistoryPoints,
  shouldReportChannelError,
  type AlertRulesConfig,
  type AlertsPayload,
  type AlertSummaryPayload,
  type DockerContainerItem,
  type HistoryMetricKey,
  type HistoryPoint,
  type PollingSequenceState,
  type SmartDriveItem,
  type SmartScheduleConfig,
  type SmartScheduleFrequency,
  type SmartTestsPayload,
  type SmartTestSummaryPayload,
  type UpsSnapshot,
} from './lib/deviceManagerState';
import { AdaptivePicker } from './components/AdaptivePicker';
import { HyperGlassCheckbox } from './components/HyperGlassCheckbox';
import { HyperGlassIcon } from './components/HyperGlassIcon';
import { HyperGlassNumberInput } from './components/HyperGlassNumberInput';
import { InteractiveChart } from './components/InteractiveChart';
import { NotificationBell } from './components/NotificationBell';
import {
  NotificationCenterProvider,
  NotificationToastHost,
  useToast,
} from './components/NotificationCenterProvider';
import { ProgressBar } from './components/ProgressBar';
import { SkipLink } from './components/SkipLink';
import { UpsMonitorConnection } from './components/UpsMonitorConnection';
import {
  WorkbenchErrorState,
  type WorkbenchLoadStatus,
} from './components/WorkbenchErrorState';
import { ThemeProvider, useTheme } from './components/ThemeProvider';
import { useDesktopScrollViewport } from './components/useDesktopScrollViewport';
import { detectFrontendHostChannel } from './lib/navigation';

export interface LiveSnapshotPayload {
  ok?: boolean;
  sampledAtMs?: number;
  updatedAt?: string;
  hostname?: string;
  platform?: string;
  kernel?: string;
  uptimeSec?: number | null;
  cpu?: {
    percent: number | null;
    source?: string;
    cores?: number;
    load?: {
      load1: number;
      load5: number;
      load15: number;
    } | null;
  };
  memory?: {
    available?: boolean;
    percent: number | null;
    totalBytes: number | null;
    usedBytes: number | null;
    availBytes?: number | null;
    cachedBytes?: number | null;
    swapTotalBytes?: number | null;
    swapUsedBytes?: number | null;
    swapPercent?: number | null;
  };
  storage?: {
    mount?: string;
    percent: number | null;
    totalBytes: number | null;
    usedBytes: number | null;
    freeBytes: number | null;
    source?: string;
  };
  network?: {
    interfaces?: string[];
    rxBps: number | null;
    txBps: number | null;
    unit?: string;
    source?: string;
  };
  diskIo?: {
    devices?: string[];
    readBps: number | null;
    writeBps: number | null;
    unit?: string;
    source?: string;
  };
  sensors?: {
    temperatures?: Array<{
      id: string;
      label: string;
      celsius: number;
      source?: string;
    }>;
    fans?: Array<{
      id: string;
      label: string;
      rpm: number;
      source?: string;
    }>;
    summary?: {
      maxCelsius: number | null;
      avgCelsius: number | null;
      tempCount?: number;
      fanCount?: number;
    };
  };
  ups?: UpsSnapshot;
  alertSummary?: AlertSummaryPayload;
  smartTestSummary?: SmartTestSummaryPayload;
}

export interface DetailsSnapshotPayload {
  ok?: boolean;
  sampledAtMs?: number;
  drives?: {
    available: boolean;
    cachedAtMs: number | null;
    ttlSec: number;
    standbyProtected?: boolean;
    items: SmartDriveItem[];
  };
  docker?: {
    available: boolean;
    cachedAtMs: number | null;
    statsTtlSec: number;
    serviceActive: boolean;
    version: string | null;
    error: string | null;
    counts?: {
      total: number;
      running: number;
      exited: number;
      other: number;
    };
    containers: DockerContainerItem[];
  };
  history?: {
    intervalSec: number;
    maxPoints: number;
    cursor?: string | null;
    incremental?: boolean;
    points: HistoryPoint[];
  };
  smartTests?: SmartTestsPayload;
  alerts?: AlertsPayload;
}

const EMPTY_HISTORY_POINTS: ReadonlyArray<HistoryPoint> = [];

export type UpsPolicySyncState = 'idle' | 'submitting' | 'reconciling' | 'unconfirmed';

interface UpsObservation {
  sampledAtMs: number;
  ups: UpsSnapshot;
}

const UPS_SAMPLE_TTL_MS = 3500;

type UpsSource = 'live' | 'watch' | 'monitor';
type TimedUps = { ups: UpsSnapshot; sampledAtMs?: number | null; boot: string; tick?: number | null; until: number; bootOrder: number };
type UpsReadings = Partial<Record<UpsSource, TimedUps>>;

export function receiveUps(readings: UpsReadings, source: UpsSource, ups: UpsSnapshot | undefined,
  sampledAtMs: number | null | undefined, now: number): UpsReadings {
  if (!ups) return { ...readings, [source]: undefined };
  const boot = ups.sampleBootMs == null ? 'legacy' : ups.timer?.bootId ?? 'boottime';
  const tick = ups.sampleBootMs ?? sampledAtMs;
  const prev = readings[source];
  const sameBoot = prev?.boot === boot;
  if (sameBoot && tick != null && prev.tick != null && (tick < prev.tick ||
    (tick === prev.tick && (ups.requestRevision ?? 0) < (prev.ups.requestRevision ?? 0)))) return readings;
  let until = now + UPS_SAMPLE_TTL_MS - Math.max(0, ups.sampleAgeMs ?? 0);
  // Delivery on another channel or an updated shutdown result isn't a new hardware sample.
  let newestOrder = 0;
  for (const other of Object.values(readings)) {
    newestOrder = Math.max(newestOrder, other?.bootOrder ?? 0);
    if (other?.boot === boot && tick != null && other.tick === tick) until = Math.min(until, other.until);
  }
  const bootOrder = sameBoot && prev.until > now ? prev.bootOrder : newestOrder + 1;
  return { ...readings, [source]: { ups, sampledAtMs, boot, tick, until, bootOrder } };
}

export function selectUpsReading({ live, watch, monitor }: UpsReadings, liveFailed: boolean, now: number) {
  const newer = (a: TimedUps, b: TimedUps) =>
    a.tick === b.tick ? (a.ups.requestRevision ?? 0) >= (b.ups.requestRevision ?? 0) : (a.tick ?? -1) > (b.tick ?? -1);
  // Boot IDs have no ordering. Between observers, keep the established fresh boot;
  // a delayed reply from a different boot may only take over after expiration.
  let obs = watch ?? monitor;
  if (watch && monitor) {
    const useMonitor = watch.boot === monitor.boot ? newer(monitor, watch)
      : (monitor.until > now && (watch.until <= now || monitor.bootOrder < watch.bootOrder));
    if (useMonitor) obs = monitor;
  }
  const fromObserver = !!obs && (!live || (obs.boot === live.boot ? newer(obs, live)
    : obs.until > now && (liveFailed || live.until <= now)));
  const sample = fromObserver ? obs : live;
  const stale = (!fromObserver && liveFailed) || (sample != null && sample.until <= now);
  return { ups: sample?.ups, sampledAtMs: sample?.sampledAtMs, stale, expiresAt: stale ? undefined : sample?.until };
}

export interface DeviceManagerMountContext {
  basePath?: string;
  marketPath?: string;
  session?: string;
  csrf?: string;
  assetBase?: string;
  onReturn?: (() => void) | null;
  shadowHost?: HTMLElement | ShadowRoot | null;
  initialLive?: LiveSnapshotPayload | null;
  initialDetails?: DetailsSnapshotPayload | null;
  initialPolicySyncState?: UpsPolicySyncState;
}

export interface DeviceManagerRuntimeEnv {
  basePath: string;
  sessionToken: string;
  csrfToken: string;
  assetBase?: string;
  clientId?: string;
  fetchImpl?: typeof fetch;
  setIntervalImpl?: (handler: () => void, timeoutMs: number) => unknown;
  clearIntervalImpl?: (id: unknown) => void;
  setTimeoutImpl?: (handler: () => void, timeoutMs: number) => unknown;
  clearTimeoutImpl?: (id: unknown) => void;
  liveTimeoutMs?: number;
  detailsTimeoutMs?: number;
  policyTimeoutMs?: number;
  documentLike?: {
    hidden?: boolean;
    addEventListener?: (type: string, listener: () => void) => void;
    removeEventListener?: (type: string, listener: () => void) => void;
  } | null;
  onLiveUpdate: (
    updater: (prev: LiveSnapshotPayload | null) => LiveSnapshotPayload | null,
  ) => void;
  onDetailsUpdate: (details: DetailsSnapshotPayload) => void;
  onUpsObservation?: (sample: UpsObservation | null) => void;
  onToast: (message: string) => void;
  onPageHiddenChange?: (hidden: boolean) => void;
  onMutatingChange?: (mutating: boolean) => void;
  onPolicySyncStateChange?: (state: UpsPolicySyncState) => void;
  onChannelError?: (message: string | null, channel: 'live' | 'details') => void;
}

export interface DeviceManagerRuntimeController {
  start: () => void;
  stop: () => void;
  fetchLive: (options?: { force?: boolean }) => Promise<boolean>;
  fetchDetails: (options?: { force?: boolean; fullHistory?: boolean; refresh?: boolean }) => Promise<boolean>;
  refreshAll: () => Promise<void>;
  toggleUpsPolicy: (nextEnabled: boolean) => Promise<void>;
  getState: () => {
    active: boolean;
    mutating: boolean;
    policySyncState: UpsPolicySyncState;
    seqTracker: PollingSequenceState;
  };
}

export function resolveDeviceManagerBasePath(
  explicitBase?: string,
  shadowHost?: ShadowRoot | HTMLElement | null,
): string {
  const cleanedExplicit = (explicitBase ?? '').trim().replace(/^\/[A-Za-z]:(?=\/|$)/, '');
  if (
    cleanedExplicit &&
    cleanedExplicit !== '__COMMUNITY_BASE_PATH__' &&
    !cleanedExplicit.startsWith('__')
  ) {
    return cleanedExplicit.replace(/\/+$/, '');
  }
  const metaRoot: ParentNode | null = shadowHost
    ? typeof shadowHost.querySelector === 'function'
      ? shadowHost
      : null
    : typeof document !== 'undefined'
      ? document
      : null;
  if (metaRoot) {
    const metaVal =
      (metaRoot.querySelector<HTMLMetaElement>('meta[name="plugin-base-path"]')?.content?.trim() ?? '')
        .replace(/^\/[A-Za-z]:(?=\/|$)/, '');
    if (metaVal && metaVal !== '__COMMUNITY_BASE_PATH__' && !metaVal.startsWith('__')) {
      return metaVal.replace(/\/+$/, '');
    }
  }
  if (!shadowHost && typeof window !== 'undefined') {
    const pathname = (window.location.pathname || '').replace(/^\/[A-Za-z]:(?=\/|$)/, '');
    const appSubRoute = pathname.match(/^(\/plugin\/[^/]+\/pluginhub\/apps\/[^/]+)/);
    if (appSubRoute) {
      return appSubRoute[1];
    }
    const directRoute = pathname.match(/^(\/plugin\/[^/]+\/[^/]+)/);
    if (directRoute) {
      return directRoute[1];
    }
  }
  return '';
}

export function resolveDeviceManagerMarketPath(
  contextMarketPath?: string,
  basePath?: string,
  shadowHost?: ShadowRoot | HTMLElement | null,
): string {
  const fromCtx = (contextMarketPath ?? '').trim().replace(/^\/[A-Za-z]:(?=\/|$)/, '');
  if (
    fromCtx &&
    fromCtx !== '__PLUGIN_MARKET_PATH__' &&
    fromCtx.startsWith('/') &&
    !fromCtx.startsWith('//') &&
    !fromCtx.includes('\\') &&
    !fromCtx.split(/[?#]/)[0].split('/').includes('..')
  ) {
    return fromCtx;
  }
  const metaRoot: ParentNode | null = shadowHost
    ? typeof shadowHost.querySelector === 'function'
      ? shadowHost
      : null
    : typeof document !== 'undefined'
      ? document
      : null;
  if (metaRoot) {
    const metaVal =
      (metaRoot.querySelector<HTMLMetaElement>('meta[name="plugin-market-path"]')?.content?.trim() ?? '')
        .replace(/^\/[A-Za-z]:(?=\/|$)/, '');
    if (
      metaVal &&
      metaVal !== '__PLUGIN_MARKET_PATH__' &&
      metaVal.startsWith('/') &&
      !metaVal.startsWith('//') &&
      !metaVal.includes('\\') &&
      !metaVal.split(/[?#]/)[0].split('/').includes('..')
    ) {
      return metaVal;
    }
  }
  const cleanBase = (basePath ?? '').trim();
  const pluginMatch = cleanBase.match(/^(\/plugin\/[^/]+)\//);
  if (pluginMatch) {
    return `${pluginMatch[1]}/pluginhub/`;
  }
  return '/';
}

export function resolveMetaToken(
  name: string,
  fallback?: string,
  shadowHost?: ShadowRoot | HTMLElement | null,
): string {
  const trimmedFallback = (fallback ?? '').trim();
  if (
    trimmedFallback &&
    trimmedFallback !== '__CSRF_TOKEN__' &&
    trimmedFallback !== '__SESSION_TOKEN__'
  ) {
    return trimmedFallback;
  }
  const metaRoot: ParentNode | null = shadowHost
    ? typeof shadowHost.querySelector === 'function'
      ? shadowHost
      : null
    : typeof document !== 'undefined'
      ? document
      : null;
  if (metaRoot) {
    const val = metaRoot.querySelector<HTMLMetaElement>(`meta[name="${name}"]`)?.content?.trim() ?? '';
    if (val && val !== '__CSRF_TOKEN__' && val !== '__SESSION_TOKEN__') {
      return val;
    }
  }
  return '';
}

export function buildApiUrl(basePath: string, relPath: string, assetBase?: string): string {
  const cleanRel = relPath.replace(/^\/+/, '');
  const resolvedPath = !basePath
    ? `./${cleanRel}`
    : `${basePath.replace(/\/+$/, '')}/${cleanRel}`;
  const trimmedAssetBase = (assetBase ?? '').trim();
  if (trimmedAssetBase && typeof URL === 'function') {
    try {
      const parsed = new URL(trimmedAssetBase);
      if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
        return new URL(resolvedPath, parsed.href).href;
      }
    } catch {
      // Ignore malformed assetBase and fall back to relative path
    }
  }
  return resolvedPath;
}

interface InFlightRequestControl {
  reqSeq: number;
  controller: AbortController | null;
  timeoutId: unknown;
  expectedAbort: boolean;
  cancelWait: ((reason: Error) => void) | null;
}

/**
 * Creates the dual-channel polling + UPS policy mutation runtime coordinator.
 * Enforces:
 * 1. Per-channel in-flight backpressure on periodic 2s/15s polling so slow responses
 *    (>2s) are never starved by overlapping request issuance.
 * 2. Per-request AbortController + timeout watchdog (covering both headers and body read)
 *    so a hung connection releases `inFlightSeq` and automatically recovers on the next tick.
 * 3. Monotonic sequence acceptance so out-of-order responses never overwrite newer state.
 * 4. In-flight live GET invalidation & abort when POST /api/ups/policy runs or stop() is called.
 */
export function createDeviceManagerRuntimeController(
  env: DeviceManagerRuntimeEnv,
): DeviceManagerRuntimeController {
  const fetchFn =
    env.fetchImpl ?? (typeof fetch !== 'undefined' ? fetch.bind(globalThis) : undefined);
  const setIntervalFn: (handler: () => void, timeoutMs: number) => unknown =
    env.setIntervalImpl ??
    (typeof window !== 'undefined' && typeof window.setInterval === 'function'
      ? (fn, ms) => window.setInterval(fn, ms)
      : (fn, ms) => setInterval(fn, ms));
  const clearIntervalFn: (id: unknown) => void =
    env.clearIntervalImpl ??
    (typeof window !== 'undefined' && typeof window.clearInterval === 'function'
      ? (id) => window.clearInterval(id as number)
      : (id) => clearInterval(id as ReturnType<typeof setInterval>));
  const setTimeoutFn: (handler: () => void, timeoutMs: number) => unknown =
    env.setTimeoutImpl ??
    (typeof window !== 'undefined' && typeof window.setTimeout === 'function'
      ? (fn, ms) => window.setTimeout(fn, ms)
      : (fn, ms) => setTimeout(fn, ms));
  const clearTimeoutFn: (id: unknown) => void =
    env.clearTimeoutImpl ??
    (typeof window !== 'undefined' && typeof window.clearTimeout === 'function'
      ? (id) => window.clearTimeout(id as number)
      : (id) => clearTimeout(id as ReturnType<typeof setTimeout>));
  const liveTimeoutMs = env.liveTimeoutMs ?? 8000;
  const detailsTimeoutMs = env.detailsTimeoutMs ?? 20000;
  const policyTimeoutMs = env.policyTimeoutMs ?? 8000;
  const doc =
    env.documentLike !== undefined
      ? env.documentLike
      : typeof document !== 'undefined'
        ? document
        : null;

  let seqTracker: PollingSequenceState = createPollingSequenceTracker();
  let active = true;
  let mutating = false;
  let policySyncState: UpsPolicySyncState = 'idle';
  // Per-controller instance ID + monotonic sequence prevents a delayed POST from
  // this same mount instance from overwriting a subsequent toggle after timeout,
  // without colliding across remounts/reloads (cross-instance global ordering is out of scope).
  let policyMutationSeq = 0;
  const clientId =
    (env.clientId ?? '').trim() ||
    `dm-ctrl-${
      typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
        ? crypto.randomUUID()
        : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
    }`;
  let liveTimer: unknown = null;
  let detailsTimer: unknown = null;
  const inFlightControls: Record<'live' | 'details', Map<number, InFlightRequestControl>> = {
    live: new Map<number, InFlightRequestControl>(),
    details: new Map<number, InFlightRequestControl>(),
  };
  let activePolicyControl: InFlightRequestControl | null = null;
  let watchRequest: AbortController | null = null;
  let watchDeadline: unknown = null;
  let watchRetry: unknown = null;
  let watchMode = '';
  let acceptedHistoryPoints: HistoryPoint[] = [];
  let historyCursor: string | null = null;

  const setPolicySync = (next: UpsPolicySyncState) => {
    if (policySyncState === next) {
      return;
    }
    policySyncState = next;
    if (active) {
      env.onPolicySyncStateChange?.(next);
    }
  };

  const buildHeaders = (includeCsrf = false): Record<string, string> => {
    const headers: Record<string, string> = {
      Accept: 'application/json',
    };
    if (env.sessionToken) {
      headers['X-DeviceManager-Session'] = env.sessionToken;
    }
    if (includeCsrf && env.csrfToken) {
      headers['X-CSRF-Token'] = env.csrfToken;
    }
    return headers;
  };

  const stopUpsWatch = () => {
    if (watchDeadline !== null) clearTimeoutFn(watchDeadline);
    watchDeadline = null;
    if (watchRetry !== null) clearTimeoutFn(watchRetry);
    watchRetry = null;
    watchRequest?.abort();
    watchRequest = null;
    watchMode = '';
  };

  const watchUps = async (): Promise<void> => {
    if (!active || doc?.hidden || watchRequest || !fetchFn || !env.onUpsObservation) return;
    const request = new AbortController();
    watchRequest = request;
    watchDeadline = setTimeoutFn(() => request.abort(), 19000);
    let nextPollMs = 2000;
    try {
      const path = watchMode ? `api/ups/watch?mode=${watchMode}` : 'api/ups/watch';
      const response = await fetchFn(buildApiUrl(env.basePath, path, env.assetBase), {
        credentials: 'same-origin', cache: 'no-store', headers: buildHeaders(), signal: request.signal,
      });
      if (!response.ok) return;
      const data = await response.json();
      if (request.signal.aborted || data?.ok !== true || !Number.isFinite(data.sampledAtMs) || !data.ups) return;
      env.onUpsObservation({ ups: data.ups, sampledAtMs: data.sampledAtMs });
      watchMode = ['ADAPTER', 'UPS', 'DISABLE'].includes(data.ups.state) ? data.ups.state : 'UNKNOWN';
      nextPollMs = 0; // The next request waits at the service for a change or a fresh battery tick.
    } catch {
      // Keep the last confirmed UPS observation while the regular polls and watch reconnect.
    } finally {
      if (watchRequest === request) {
        clearTimeoutFn(watchDeadline);
        watchDeadline = null;
        watchRequest = null;
        watchRetry = setTimeoutFn(() => {
          watchRetry = null;
          void watchUps();
        }, nextPollMs);
      }
    }
  };

  const abortSingleControl = (control: InFlightRequestControl, expectedAbort: boolean) => {
    control.expectedAbort = expectedAbort;
    if (control.timeoutId !== null) {
      clearTimeoutFn(control.timeoutId);
      control.timeoutId = null;
    }
    try {
      control.controller?.abort();
    } catch {
      // Ignore abort errors
    }
    control.cancelWait?.(new Error(expectedAbort ? 'Request cancelled' : 'Request timed out'));
  };

  const abortChannelInFlight = (channel: 'live' | 'details', expectedAbort = true) => {
    const controls = inFlightControls[channel];
    if (controls.size === 0) {
      return;
    }
    for (const control of controls.values()) {
      abortSingleControl(control, expectedAbort);
    }
    controls.clear();
  };

  const abortPolicyInFlight = (expectedAbort = true) => {
    if (!activePolicyControl) {
      return;
    }
    const current = activePolicyControl;
    activePolicyControl = null;
    abortSingleControl(current, expectedAbort);
  };

  const runChannelGet = async <T extends { ok?: boolean; error?: string }>(
    channel: 'live' | 'details',
    relPath: string,
    timeoutMs: number,
    defaultErrorPrefix: string,
    onSuccess: (payload: T) => void,
    options?: { force?: boolean },
  ): Promise<boolean> => {
    if (!active || !fetchFn) {
      return false;
    }
    if (!options?.force && !canStartChannelPoll(seqTracker, channel)) {
      return false;
    }
    const issued = issueChannelRequest(seqTracker, channel);
    seqTracker = issued.nextState;
    const reqSeq = issued.requestSeq;
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const control: InFlightRequestControl = {
      reqSeq,
      controller,
      timeoutId: null,
      expectedAbort: false,
      cancelWait: null,
    };
    inFlightControls[channel].set(reqSeq, control);

    try {
      const result = await new Promise<{ status: number; ok: boolean; body: T | null }>(
        (resolve, reject) => {
          control.cancelWait = reject;
          control.timeoutId = setTimeoutFn(() => {
            if (control.timeoutId !== null) {
              clearTimeoutFn(control.timeoutId);
              control.timeoutId = null;
            }
            try {
              controller?.abort();
            } catch {
              // Ignore abort errors
            }
            reject(new Error(`${defaultErrorPrefix}超时`));
          }, timeoutMs);

          fetchFn(buildApiUrl(env.basePath, relPath, env.assetBase), {
            method: 'GET',
            credentials: 'same-origin',
            cache: 'no-store',
            headers: buildHeaders(false),
            signal: controller?.signal,
          })
            .then(async (resp) => {
              const body = (await resp.json().catch(() => null)) as T | null;
              resolve({ status: resp.status, ok: resp.ok, body });
            })
            .catch(reject);
        },
      );

      if (!active || control.expectedAbort) {
        return false;
      }
      if (!result.ok || result.body?.ok === false) {
        throw new Error(result.body?.error || `${defaultErrorPrefix} (${result.status})`);
      }
      if (result.body?.ok !== true) {
        throw new Error(`${defaultErrorPrefix}（HTTP ${result.status}，未收到有效的设备管家采样）`);
      }
      const check = acceptChannelResponse(seqTracker, channel, reqSeq);
      seqTracker = check.nextState;
      if (!check.accepted) {
        return false;
      }
      onSuccess(result.body);
      env.onChannelError?.(null, channel);
      if (
        channel === 'live' &&
        (policySyncState === 'unconfirmed' || policySyncState === 'reconciling')
      ) {
        setPolicySync('idle');
      }
      return true;
    } catch (err) {
      if (
        active &&
        !control.expectedAbort &&
        shouldReportChannelError(seqTracker, channel, reqSeq)
      ) {
        const msg = err instanceof Error ? err.message : defaultErrorPrefix;
        env.onChannelError?.(msg, channel);
        env.onToast(msg);
      }
      return false;
    } finally {
      if (control.timeoutId !== null) {
        clearTimeoutFn(control.timeoutId);
        control.timeoutId = null;
      }
      inFlightControls[channel].delete(reqSeq);
      seqTracker = completeChannelRequest(seqTracker, channel, reqSeq);
    }
  };

  const fetchLive = async (options?: { force?: boolean }): Promise<boolean> => {
    return runChannelGet<LiveSnapshotPayload & { error?: string }>(
      'live',
      'api/live',
      liveTimeoutMs,
      '整机指标采样请求失败',
      (body) => env.onLiveUpdate(() => body),
      options,
    );
  };

  const fetchDetails = async (options?: {
    force?: boolean;
    fullHistory?: boolean;
    refresh?: boolean;
  }): Promise<boolean> => {
    const pointsAtRequest = acceptedHistoryPoints;
    const params = new URLSearchParams();
    if (!options?.fullHistory && historyCursor) {
      params.set('historyCursor', historyCursor);
    }
    if (options?.refresh) {
      params.set('refresh', '1');
    }
    const query = params.toString();
    const relPath = query ? `api/details?${query}` : 'api/details';
    return runChannelGet<DetailsSnapshotPayload & { error?: string }>(
      'details',
      relPath,
      detailsTimeoutMs,
      '详情采样请求失败',
      (body) => {
        if (body.history) {
          const incremental = body.history.incremental === true;
          const mergedPoints = mergeHistoryPoints(
            incremental ? pointsAtRequest : acceptedHistoryPoints,
            body.history.points,
            {
              incremental,
              maxPoints: body.history.maxPoints,
            },
          );
          acceptedHistoryPoints = mergedPoints;
          historyCursor =
            typeof body.history.cursor === 'string' && body.history.cursor.trim().length > 0
              ? body.history.cursor.trim()
              : null;
          env.onDetailsUpdate({
            ...body,
            history: {
              ...body.history,
              points: mergedPoints,
            },
          });
          return;
        }
        env.onDetailsUpdate(body);
      },
      options,
    );
  };

  const refreshAll = async (): Promise<void> => {
    await Promise.all([
      fetchLive({ force: true }),
      fetchDetails({ force: true, fullHistory: true, refresh: true }),
    ]);
  };

  const toggleUpsPolicy = async (nextEnabled: boolean): Promise<void> => {
    if (!active || mutating || !fetchFn) {
      return;
    }
    const mutationSeq = ++policyMutationSeq;
    mutating = true;
    env.onMutatingChange?.(true);
    setPolicySync('submitting');
    // Abort and invalidate any in-flight live GET issued before the policy mutation started
    abortChannelInFlight('live', true);
    seqTracker = invalidateChannelInFlight(seqTracker, 'live');

    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const policyControl: InFlightRequestControl = {
      reqSeq: mutationSeq,
      controller,
      timeoutId: null,
      expectedAbort: false,
      cancelWait: null,
    };
    activePolicyControl = policyControl;

    try {
      const result = await new Promise<{
        status: number;
        ok: boolean;
        body: {
          ok?: boolean;
          applied?: boolean;
          ups?: UpsSnapshot;
          error?: string;
        } | null;
      }>((resolve, reject) => {
        policyControl.cancelWait = reject;
        policyControl.timeoutId = setTimeoutFn(() => {
          if (policyControl.timeoutId !== null) {
            clearTimeoutFn(policyControl.timeoutId);
            policyControl.timeoutId = null;
          }
          try {
            controller?.abort();
          } catch {
            // Ignore abort errors
          }
          reject(new Error('UPS 策略提交结果待确认，正在同步服务端状态…'));
        }, policyTimeoutMs);

        fetchFn(buildApiUrl(env.basePath, 'api/ups/policy', env.assetBase), {
          method: 'POST',
          credentials: 'same-origin',
          cache: 'no-store',
          headers: {
            ...buildHeaders(true),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({
            enabled: nextEnabled,
            clientId,
            clientSeq: mutationSeq,
          }),
          signal: controller?.signal,
        })
          .then(async (resp) => {
            const body = (await resp.json().catch(() => null)) as {
              ok?: boolean;
              applied?: boolean;
              ups?: UpsSnapshot;
              error?: string;
            } | null;
            resolve({ status: resp.status, ok: resp.ok, body });
          })
          .catch(reject);
      });

      if (!active || policyControl.expectedAbort) {
        return;
      }
      if (
        !result.ok ||
        !result.body?.ok ||
        result.body.applied === false ||
        !result.body.ups ||
        Boolean(result.body.ups.policyEnabled) !== nextEnabled
      ) {
        throw new Error(
          result.body?.error || `设置 UPS 保护策略未生效 (${result.status})`,
        );
      }
      // Abort and invalidate any live GET issued while POST was in flight so stale snapshots cannot overwrite
      abortChannelInFlight('live', true);
      seqTracker = invalidateChannelInFlight(seqTracker, 'live');
      const updatedUps = result.body.ups;
      stopUpsWatch();
      env.onUpsObservation?.(null);
      env.onLiveUpdate((prev) =>
        prev ? { ...prev, ups: updatedUps } : { ok: true, ups: updatedUps },
      );
      setPolicySync('idle');
      void watchUps();
      env.onToast(
        nextEnabled
          ? '已开启设备管家电池供电关机策略'
          : '已关闭设备管家关机策略，插件倒计时已清除',
      );
      void fetchLive({ force: true });
    } catch (err) {
      abortChannelInFlight('live', true);
      seqTracker = invalidateChannelInFlight(seqTracker, 'live');
      if (active && !policyControl.expectedAbort) {
        setPolicySync('reconciling');
        env.onToast(err instanceof Error ? err.message : '更新 UPS 策略失败');
        // Keep mutating=true while awaiting reconciliation GET so no conflicting POST can race
        const reconciled = await fetchLive({ force: true });
        if (active && !policyControl.expectedAbort && policySyncState === 'reconciling') {
          setPolicySync(reconciled ? 'idle' : 'unconfirmed');
        }
      }
    } finally {
      if (policyControl.timeoutId !== null) {
        clearTimeoutFn(policyControl.timeoutId);
        policyControl.timeoutId = null;
      }
      if (activePolicyControl === policyControl) {
        activePolicyControl = null;
      }
      mutating = false;
      if (active) {
        env.onMutatingChange?.(false);
      }
    }
  };

  const onVisibilityChange = () => {
    if (!active) {
      return;
    }
    const hidden = Boolean(doc?.hidden);
    env.onPageHiddenChange?.(hidden);
    if (hidden) {
      stopUpsWatch();
    } else {
      void watchUps();
      void fetchLive();
      void fetchDetails();
    }
  };

  const clearTimers = () => {
    if (liveTimer !== null) {
      clearIntervalFn(liveTimer);
      liveTimer = null;
    }
    if (detailsTimer !== null) {
      clearIntervalFn(detailsTimer);
      detailsTimer = null;
    }
  };

  const start = () => {
    clearTimers();
    active = true;
    const hidden = Boolean(doc?.hidden);
    env.onPageHiddenChange?.(hidden);
    if (!hidden) {
      void watchUps();
      void fetchLive();
      void fetchDetails();
    }
    liveTimer = setIntervalFn(() => {
      if (active && !doc?.hidden) {
        void fetchLive();
      }
    }, 2000);
    detailsTimer = setIntervalFn(() => {
      if (active && !doc?.hidden) {
        void fetchDetails();
      }
    }, 15000);
    doc?.addEventListener?.('visibilitychange', onVisibilityChange);
  };

  const stop = () => {
    active = false;
    stopUpsWatch();
    clearTimers();
    doc?.removeEventListener?.('visibilitychange', onVisibilityChange);
    abortChannelInFlight('live', true);
    abortChannelInFlight('details', true);
    abortPolicyInFlight(true);
    seqTracker = invalidateChannelInFlight(
      invalidateChannelInFlight(seqTracker, 'live'),
      'details',
    );
  };

  return {
    start,
    stop,
    fetchLive,
    fetchDetails,
    refreshAll,
    toggleUpsPolicy,
    getState: () => ({
      active,
      mutating,
      policySyncState,
      seqTracker,
    }),
  };
}

export function resolveDeviceManagerSummaryValue(
  live: Pick<LiveSnapshotPayload, 'uptimeSec'> | null,
  liveError: string | null,
  loadStatus: WorkbenchLoadStatus,
): string {
  if (liveError && !live) {
    return '遥测暂不可用';
  }
  if (live?.uptimeSec !== undefined && live?.uptimeSec !== null) {
    return `运行 ${formatUptimeZh(live.uptimeSec)}`;
  }
  if (liveError || loadStatus === 'error') {
    return '遥测暂不可用';
  }
  if (!live) {
    return '未获取';
  }
  return '运行状态正常';
}

export const DeviceManagerWorkbench: React.FC<{
  context?: DeviceManagerMountContext;
}> = ({ context }) => {
  const { resolvedTheme } = useTheme();
  const basePath = useMemo(
    () => resolveDeviceManagerBasePath(context?.basePath, context?.shadowHost),
    [context?.basePath, context?.shadowHost],
  );
  const sessionToken = useMemo(
    () => resolveMetaToken('session-token', context?.session, context?.shadowHost),
    [context?.session, context?.shadowHost],
  );
  const csrfToken = useMemo(
    () => resolveMetaToken('csrf-token', context?.csrf, context?.shadowHost),
    [context?.csrf, context?.shadowHost],
  );

  const [{ live, readings }, setSnapshots] = useState(() => {
    const live = context?.initialLive ?? null;
    return { live, readings: receiveUps({}, 'live', live?.ups, live?.ups?.sampledAtMs, performance.now()) };
  });
  const [details, setDetails] = useState<DetailsSnapshotPayload | null>(
    () => context?.initialDetails ?? null,
  );
  const setLive = useCallback((update: (prev: LiveSnapshotPayload | null) => LiveSnapshotPayload | null) => {
    const now = performance.now();
    setSnapshots(prev => {
      const live = update(prev.live);
      return { live, readings: receiveUps(prev.readings, 'live', live?.ups, live?.ups?.sampledAtMs, now) };
    });
  }, []);
  const acceptObservation = useCallback((source: 'watch' | 'monitor', next: UpsObservation | null) => {
    const now = performance.now();
    setSnapshots(prev => ({ ...prev, readings: next
      ? receiveUps(prev.readings, source, next.ups, next.sampledAtMs, now)
      : { live: prev.readings.live } })); // policy changes invalidate both observation channels
  }, []);
  const onWatch = useCallback((next: UpsObservation | null) => acceptObservation('watch', next), [acceptObservation]);
  const onMonitor = useCallback((next: UpsObservation) => acceptObservation('monitor', next), [acceptObservation]);
  const [activeMetric, setActiveMetric] = useState<HistoryMetricKey>('cpuPercent');
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const [upsMutating, setUpsMutating] = useState<boolean>(false);
  const [upsPolicySyncState, setUpsPolicySyncState] = useState<UpsPolicySyncState>(
    () => context?.initialPolicySyncState ?? 'idle',
  );
  const [liveError, setLiveError] = useState<string | null>(null);
  const [detailsError, setDetailsError] = useState<string | null>(null);
  const [loadStatus, setLoadStatus] = useState<WorkbenchLoadStatus>(() =>
    context?.initialLive ? 'ready' : 'loading',
  );
  const [pageHidden, setPageHidden] = useState<boolean>(() =>
    typeof document !== 'undefined' ? Boolean(document.hidden) : false,
  );
  const [smartActionBusy, setSmartActionBusy] = useState<Record<string, boolean>>({});
  const [pendingWakeConfirm, setPendingWakeConfirm] = useState<{
    device: string;
    action: 'short' | 'long';
    powerState?: 'standby' | 'unknown';
  } | null>(null);
  const [schedulerOpen, setSchedulerOpen] = useState<boolean>(false);
  const [scheduleDraft, setScheduleDraft] = useState<SmartScheduleConfig>(() =>
    createDefaultSmartSchedule(),
  );
  const [scheduleDirty, setScheduleDirty] = useState<boolean>(false);
  const [scheduleSaving, setScheduleSaving] = useState<boolean>(false);
  const [alertRulesOpen, setAlertRulesOpen] = useState<boolean>(false);
  const [alertDraft, setAlertDraft] = useState<AlertRulesConfig>(() =>
    createDefaultAlertRules(),
  );
  const [alertDirty, setAlertDirty] = useState<boolean>(false);
  const [alertSaving, setAlertSaving] = useState<boolean>(false);

  const controllerRef = useRef<DeviceManagerRuntimeController | null>(null);
  const showToast = useToast();

  // Sync resolved theme to ShadowRoot host element and .dm-shell when embedded in Hub Store
  useEffect(() => {
    const shadowTarget = context?.shadowHost;
    if (!shadowTarget) {
      return;
    }
    const hostEl =
      'host' in shadowTarget && shadowTarget.host instanceof HTMLElement
        ? shadowTarget.host
        : shadowTarget instanceof HTMLElement
          ? shadowTarget
          : null;
    if (hostEl) {
      hostEl.setAttribute('data-theme', resolvedTheme);
    }
    if ('querySelector' in shadowTarget && typeof shadowTarget.querySelector === 'function') {
      const innerShell = shadowTarget.querySelector('.dm-shell');
      if (innerShell instanceof HTMLElement) {
        innerShell.setAttribute('data-theme', resolvedTheme);
      }
    }
  }, [context?.shadowHost, resolvedTheme]);

  // Dual-Channel Polling Lifecycle (2s /api/live, 15s /api/details) + visibilitychange pause
  const shellRef = useRef<HTMLDivElement | null>(null);
  const hostChannel = useMemo(() => detectFrontendHostChannel(), []);
  useDesktopScrollViewport(hostChannel, shellRef);

  useEffect(() => {
    const ctrl = createDeviceManagerRuntimeController({
      basePath,
      sessionToken,
      csrfToken,
      assetBase: context?.assetBase,
      onLiveUpdate: (nextLive) => {
        setLive(nextLive);
        setLoadStatus('ready');
      },
      onUpsObservation: onWatch,
      onDetailsUpdate: (nextDetails) => setDetails(nextDetails),
      onToast: showToast,
      onPageHiddenChange: setPageHidden,
      onMutatingChange: setUpsMutating,
      onPolicySyncStateChange: setUpsPolicySyncState,
      onChannelError: (message, channel) => {
        if (channel === 'live') {
          setLiveError(message);
        } else {
          setDetailsError(message);
        }
        if (message) {
          setLoadStatus('error');
        }
      },
    });
    controllerRef.current = ctrl;
    ctrl.start();
    return () => {
      ctrl.stop();
      if (controllerRef.current === ctrl) {
        controllerRef.current = null;
      }
    };
  }, [basePath, context?.assetBase, csrfToken, sessionToken, showToast, onWatch, setLive]);

  const handleManualRefresh = useCallback(async () => {
    if (!controllerRef.current) {
      return;
    }
    setRefreshing(true);
    try {
      await controllerRef.current.refreshAll();
    } finally {
      setRefreshing(false);
    }
  }, []);

  const handleToggleUpsPolicy = useCallback(
    async (nextEnabled: boolean) => {
      if (!controllerRef.current || upsMutating) {
        return;
      }
      await controllerRef.current.toggleUpsPolicy(nextEnabled);
    },
    [upsMutating],
  );

  // Sync draft configs from server details unless user has unsaved local edits
  useEffect(() => {
    if (details?.smartTests?.schedule && !scheduleDirty) {
      setScheduleDraft(details.smartTests.schedule);
    }
  }, [details?.smartTests?.schedule, scheduleDirty]);

  useEffect(() => {
    if (details?.alerts?.rules && !alertDirty) {
      setAlertDraft(details.alerts.rules);
    }
  }, [details?.alerts?.rules, alertDirty]);

  const postAuthenticatedJson = useCallback(
    async (relPath: string, payload: unknown): Promise<{ status: number; ok: boolean; body: Record<string, unknown> | null }> => {
      const headers: Record<string, string> = {
        Accept: 'application/json',
        'Content-Type': 'application/json',
      };
      if (sessionToken) {
        headers['X-DeviceManager-Session'] = sessionToken;
      }
      if (csrfToken) {
        headers['X-CSRF-Token'] = csrfToken;
      }
      const resp = await fetch(buildApiUrl(basePath, relPath, context?.assetBase), {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        headers,
        body: JSON.stringify(payload),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      return { status: resp.status, ok: resp.ok, body };
    },
    [basePath, context?.assetBase, csrfToken, sessionToken],
  );

  const handleSmartTestAction = useCallback(
    async (device: string, action: 'short' | 'long' | 'abort', options?: { confirmWake?: boolean; isStandby?: boolean }) => {
      if (action !== 'abort' && options?.isStandby && !options?.confirmWake) {
        setPendingWakeConfirm({ device, action, powerState: 'standby' });
        return;
      }
      setSmartActionBusy((prev) => ({ ...prev, [device]: true }));
      try {
        const res = await postAuthenticatedJson('api/smart/test', {
          device,
          action,
          ...(action !== 'abort' ? { confirmWake: Boolean(options?.confirmWake) } : {}),
        });
        if (res.status === 409 && res.body?.errorCode === 'STANDBY_CONFIRM_REQUIRED' && action !== 'abort') {
          const ps = res.body?.powerState === 'unknown' ? 'unknown' : 'standby';
          setPendingWakeConfirm({ device, action, powerState: ps });
          showToast(
            String(
              res.body?.error ||
                (ps === 'unknown'
                  ? '目标硬盘电源状态未知，请确认后继续'
                  : '目标硬盘处于休眠状态，请确认唤醒后继续'),
            ),
          );
          return;
        }
        if (!res.ok || res.body?.ok !== true) {
          throw new Error(String(res.body?.error || `SMART 自检操作失败 (${res.status})`));
        }
        setPendingWakeConfirm((prev) => (prev?.device === device ? null : prev));
        if (res.body?.smartTests) {
          const nextSmartTests = res.body.smartTests as SmartTestsPayload;
          setDetails((prev) => (prev ? { ...prev, smartTests: nextSmartTests } : prev));
        }
        showToast(
          action === 'abort'
            ? `已中止 ${device} 的 SMART 自检`
            : `已启动 ${device} SMART ${action === 'short' ? '快速' : '扩展'}自检`,
        );
        void controllerRef.current?.fetchDetails({ force: true });
      } catch (err) {
        showToast(err instanceof Error ? err.message : 'SMART 自检操作失败');
      } finally {
        setSmartActionBusy((prev) => ({ ...prev, [device]: false }));
      }
    },
    [postAuthenticatedJson, showToast],
  );

  const handleSaveSchedule = useCallback(async () => {
    setScheduleSaving(true);
    try {
      const res = await postAuthenticatedJson('api/smart/schedule', {
        quick: scheduleDraft.quick,
        extended: scheduleDraft.extended,
        skipStandby: scheduleDraft.skipStandby,
        devices: scheduleDraft.devices,
      });
      if (!res.ok || res.body?.ok !== true) {
        throw new Error(String(res.body?.error || `保存定时自检计划失败 (${res.status})`));
      }
      setScheduleDirty(false);
      if (res.body?.smartTests) {
        const nextSmartTests = res.body.smartTests as SmartTestsPayload;
        setDetails((prev) => (prev ? { ...prev, smartTests: nextSmartTests } : prev));
      }
      showToast('已保存 SMART 定时自检计划');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '保存定时自检计划失败');
    } finally {
      setScheduleSaving(false);
    }
  }, [postAuthenticatedJson, scheduleDraft, showToast]);

  const handleSaveAlertRules = useCallback(async () => {
    setAlertSaving(true);
    try {
      const res = await postAuthenticatedJson('api/alerts/rules', alertDraft);
      if (!res.ok || res.body?.ok !== true) {
        throw new Error(String(res.body?.error || `保存告警规则失败 (${res.status})`));
      }
      setAlertDirty(false);
      if (res.body?.alerts) {
        const nextAlerts = res.body.alerts as AlertsPayload;
        setDetails((prev) => (prev ? { ...prev, alerts: nextAlerts } : prev));
      }
      showToast('已保存硬件告警规则');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '保存告警规则失败');
    } finally {
      setAlertSaving(false);
    }
  }, [alertDraft, postAuthenticatedJson, showToast]);

  const activeSmartTests = details?.smartTests?.active ?? {};
  const smartTestHistory = details?.smartTests?.history ?? [];
  const activeAlerts = live?.alertSummary?.activeAlerts ?? details?.alerts?.activeAlerts ?? [];
  const recentAlertEvents = details?.alerts?.recentEvents ?? [];

  const [, refreshUpsClock] = useState(0);
  const { ups: upsSample, sampledAtMs: upsSampleAt, stale: upsStale, expiresAt } =
    selectUpsReading(readings, Boolean(liveError), performance.now());
  const upsTime = upsSampleAt != null ? formatWallClockTime(upsSampleAt, true) : undefined;
  useEffect(() => {
    if (expiresAt == null) return;
    const timeout = window.setTimeout(() => refreshUpsClock(n => n + 1),
      Math.max(0, Math.ceil(expiresAt - performance.now())));
    return () => window.clearTimeout(timeout);
  }, [expiresAt]);
  const upsModel = deriveUpsPanelModel(upsSample, upsStale, upsTime);

  const driveModels = useMemo(
    () => (details?.drives?.items ?? []).map(deriveSmartDriveModel),
    [details?.drives?.items],
  );

  const containerModels = useMemo(
    () => (details?.docker?.containers ?? []).map(deriveDockerContainerModel),
    [details?.docker?.containers],
  );

  const drivesHeaderLabel = useMemo(
    () => deriveDrivesHeaderLabel(details?.drives?.cachedAtMs, details?.drives?.ttlSec ?? 300),
    [details?.drives?.cachedAtMs, details?.drives?.ttlSec],
  );

  const dockerHeaderLabel = useMemo(
    () =>
      deriveDockerHeaderLabel(
        details?.docker?.cachedAtMs,
        details?.docker?.statsTtlSec ?? 10,
      ),
    [details?.docker?.cachedAtMs, details?.docker?.statsTtlSec],
  );

  const cpuPercent =
    typeof live?.cpu?.percent === 'number' && Number.isFinite(live.cpu.percent)
      ? live.cpu.percent
      : null;
  const memPercent =
    typeof live?.memory?.percent === 'number' && Number.isFinite(live.memory.percent)
      ? live.memory.percent
      : null;
  const storagePercent =
    typeof live?.storage?.percent === 'number' && Number.isFinite(live.storage.percent)
      ? live.storage.percent
      : null;

  const cpuSubText = useMemo(() => {
    if (!live?.cpu) {
      return '正在采集核心与负载指标…';
    }
    const parts: string[] = [`${live.cpu.cores ?? '--'} 核心`];
    const rawLoad = live.cpu.load as
      | { load1?: number | null; load5?: number | null; load15?: number | null }
      | readonly [number, number, number]
      | null
      | undefined;
    if (Array.isArray(rawLoad) && rawLoad.length >= 3) {
      const [l1, l5, l15] = rawLoad;
      if (
        typeof l1 === 'number' &&
        Number.isFinite(l1) &&
        typeof l5 === 'number' &&
        Number.isFinite(l5) &&
        typeof l15 === 'number' &&
        Number.isFinite(l15)
      ) {
        parts.push(`平均负载 ${l1.toFixed(2)} / ${l5.toFixed(2)} / ${l15.toFixed(2)}`);
      }
    } else if (
      rawLoad &&
      'load1' in rawLoad &&
      typeof rawLoad.load1 === 'number' &&
      Number.isFinite(rawLoad.load1) &&
      typeof rawLoad.load5 === 'number' &&
      Number.isFinite(rawLoad.load5) &&
      typeof rawLoad.load15 === 'number' &&
      Number.isFinite(rawLoad.load15)
    ) {
      parts.push(
        `平均负载 ${rawLoad.load1.toFixed(2)} / ${rawLoad.load5.toFixed(2)} / ${rawLoad.load15.toFixed(2)}`,
      );
    }
    return parts.join(' · ');
  }, [live?.cpu]);

  const memSubText = useMemo(() => {
    const mem = live?.memory;
    if (!mem || mem.available === false) {
      return '内存容量数据不可用';
    }
    const base = `已用 ${formatBytes(mem.usedBytes)} / 总计 ${formatBytes(mem.totalBytes)}`;
    if (mem.swapTotalBytes && mem.swapTotalBytes > 0) {
      return `${base} · Swap ${formatBytes(mem.swapUsedBytes)}/${formatBytes(mem.swapTotalBytes)}`;
    }
    return base;
  }, [live?.memory]);

  const storageSubText = useMemo(() => {
    const st = live?.storage;
    if (!st || st.percent === null) {
      return '存储池路径未挂载或不可读';
    }
    return `${st.mount || '/nas/pool0'} · 已用 ${formatBytes(st.usedBytes)} / 可用 ${formatBytes(st.freeBytes)}`;
  }, [live?.storage]);

  const netValueText = useMemo(() => {
    const net = live?.network;
    if (!net || (net.rxBps === null && net.txBps === null)) {
      return '不可用';
    }
    return `↓ ${formatRateBps(net.rxBps)} · ↑ ${formatRateBps(net.txBps)}`;
  }, [live?.network]);

  const netSubText = useMemo(() => {
    const ifaces = live?.network?.interfaces ?? [];
    return ifaces.length > 0 ? `活动网卡：${ifaces.join(', ')}` : '未检测到活动物理网卡';
  }, [live?.network?.interfaces]);

  const diskIoValueText = useMemo(() => {
    const dio = live?.diskIo;
    if (!dio || (dio.readBps === null && dio.writeBps === null)) {
      return '不可用';
    }
    return `读 ${formatRateBps(dio.readBps)} · 写 ${formatRateBps(dio.writeBps)}`;
  }, [live?.diskIo]);

  const diskIoSubText = useMemo(() => {
    const devs = live?.diskIo?.devices ?? [];
    return devs.length > 0 ? `监控块设备：${devs.join(', ')}` : '未检测到块设备统计';
  }, [live?.diskIo?.devices]);

  const thermalSummary = live?.sensors?.summary;
  const tempItems = (live?.sensors?.temperatures ?? []).filter(
    (item) => typeof item.celsius === 'number' && Number.isFinite(item.celsius),
  );
  const maxTempValue =
    typeof thermalSummary?.maxCelsius === 'number' && Number.isFinite(thermalSummary.maxCelsius)
      ? thermalSummary.maxCelsius
      : tempItems.length > 0
        ? Math.max(...tempItems.map((item) => item.celsius))
        : null;
  const maxTempText = maxTempValue !== null ? `${maxTempValue.toFixed(1)}°C` : '--°C';
  const avgTempValue =
    typeof thermalSummary?.avgCelsius === 'number' && Number.isFinite(thermalSummary.avgCelsius)
      ? thermalSummary.avgCelsius
      : tempItems.length > 0
        ? tempItems.reduce((sum, item) => sum + item.celsius, 0) / tempItems.length
        : null;
  const avgTempText = avgTempValue !== null ? `${avgTempValue.toFixed(1)}°C` : '--°C';
  const fanReadings = live?.sensors?.fans ?? [];

  const renderUpsSection = (placement: 'top-promoted' | 'normal') => (
    <section
      id="upsPanel"
      data-placement={placement}
      data-case={upsModel.caseKind}
      className={`hg-dm-panel hg-ups-panel hg-ups-tone-${upsModel.tone}${
        upsModel.promotedToTop ? ' is-promoted' : ''
      }`}
      aria-label="UPS 断电保护与电源监控"
    >
      <div className="hg-dm-panel-head">
        <div className="hg-dm-panel-title-wrap">
          <span className={`hg-dm-section-icon hg-tone-${upsModel.tone}`} aria-hidden="true">
            <HyperGlassIcon name="ups-power" size={18} />
          </span>
          <div>
            <h2 className="hg-dm-panel-title">NAS 供电与 UPS 保护</h2>
          </div>
        </div>
        <span
          id="upsBadge"
          className={`hg-dm-status-pill hg-pill-${upsModel.tone} tabular-nums`}
        >
          {upsModel.badgeLabel}
        </span>
      </div>

      <div className="hg-ups-body">
        <div className="hg-ups-status-col">
          <div id="upsPowerState" className="hg-ups-headline tabular-nums">
            {upsModel.headline}
          </div>
          <div id="upsTimerState" className="hg-ups-desc">
            {upsModel.description}
            {upsStale && basePath.startsWith('/plugin/') && '也可从局域网 Hub 打开设备管家查看实时读数。'}
          </div>

          <div id="upsDevicePower" className="hg-ups-desc">NAS 工作模式 · {upsModel.devicePowerText}</div>
          <div className="hg-ups-dimensions">
            <div className="hg-ups-dim-item">
              <span className="hg-ups-dim-label">NAS 供电来源</span>
              <strong className="hg-ups-dim-val tabular-nums">{upsModel.supplyText}</strong>
            </div>
            <div className="hg-ups-dim-item">
              <span className="hg-ups-dim-label">外接 UPS 连接</span>
              <strong className="hg-ups-dim-val tabular-nums">{upsModel.connectionText}</strong>
            </div>
            <div className="hg-ups-dim-item">
              <span className="hg-ups-dim-label">外接 UPS 健康</span>
              <strong className="hg-ups-dim-val tabular-nums">{upsModel.healthText}</strong>
            </div>
          </div>
        </div>

        {/* Policy Toggle Control Card */}
        <div className="hg-ups-control-col">
          <label className="hg-ups-switch-label" htmlFor="upsPolicyToggle">
            <div className="hg-ups-switch-copy">
              <span className="hg-ups-switch-title">
                设备管家关机策略 · {upsModel.policyText}
              </span>
              <span className="hg-ups-switch-note">
                {upsPolicySyncState === 'submitting'
                  ? '正在提交策略变更…'
                  : upsPolicySyncState === 'reconciling'
                    ? '策略提交结果待确认，正在向服务端对账…'
                    : upsPolicySyncState === 'unconfirmed'
                      ? '策略状态待确认（对账失败，请点击下方重新同步确认服务端生效状态）'
                      : upsModel.policyOffNotice}
              </span>
            </div>
            {upsModel.toggleChecked !== null && <span className="hg-ups-switch-control">
              <input
                id="upsPolicyToggle"
                type="checkbox"
                role="switch"
                className="hg-ups-checkbox"
                checked={upsModel.toggleChecked}
                disabled={upsModel.toggleDisabled || upsMutating || Boolean(liveError)}
                onChange={(e) => void handleToggleUpsPolicy(e.target.checked)}
              />
              <span className="hg-ups-slider" aria-hidden="true" />
            </span>}
          </label>
          {upsPolicySyncState === 'unconfirmed' && (
            <div id="upsSyncUnconfirmedBanner" className="hg-ups-unconfirmed-banner" role="alert">
              <span>上次策略提交结果未确认（对账请求失败），请同步服务端最新策略状态。</span>
              <button
                id="upsResyncBtn"
                type="button"
                className="hg-btn hg-btn-glass"
                onClick={() => void controllerRef.current?.fetchLive({ force: true })}
              >
                重新同步状态
              </button>
            </div>
          )}
        </div>
      </div>

      {/* Type C Countdown ProgressBar placed full-width below both columns */}
      {upsModel.countdownBar && (
        <div className="hg-ups-countdown-box">
          <ProgressBar
            model={upsModel.countdownBar}
            ariaLabel="设备管家关机倒计时进度"
            showHeader
          />
        </div>
      )}
    </section>
  );

  const shellContent = (
    <>
      <SkipLink />
      {/* Top Bar */}
      <header className="hg-topbar">
        <div className="hg-topbar-inner">
          <div className="hg-brand-zone">
            {typeof context?.onReturn === 'function' && (
              <button
                id="returnToMarket"
                type="button"
                className="hg-btn hg-btn-glass hg-btn-return"
                aria-label="返回插件市场"
                onClick={() => context.onReturn?.()}
              >
                <HyperGlassIcon name="arrow-left" size={15} />
                <span>
                  返回<span className="hg-topbar-btn-label">插件市场</span>
                </span>
              </button>
            )}
            <img
              className="hg-brand-logo"
              src={buildApiUrl(basePath, 'icon.svg', context?.assetBase)}
              alt=""
            />
            <h1 className="hg-brand-title">小米 NAS 设备管家</h1>
          </div>

          <div className="hg-topbar-actions">
            <button
              id="refreshBtn"
              type="button"
              className="hg-btn hg-btn-glass hg-btn-refresh"
              aria-label={refreshing ? '正在刷新全部监控数据' : '刷新全部监控数据'}
              disabled={refreshing}
              onClick={() => void handleManualRefresh()}
            >
              <HyperGlassIcon
                name={refreshing ? 'spinner' : 'refresh'}
                size={15}
                className={refreshing ? 'hg-spin' : ''}
              />
              <span className="hg-refresh-text">{refreshing ? '正在刷新…' : '刷新全部'}</span>
            </button>
            <NotificationBell />
          </div>
        </div>
      </header>

      <main id="main-content" tabIndex={-1} className="hg-main hg-dm-main">
        {(liveError || detailsError) && (
          <WorkbenchErrorState
            id="channelErrorBanner"
            variant="inline"
            message={`${liveError || detailsError}${liveError && upsSample?.available && !upsStale ? ' · UPS 仍在更新' : ''}`}
            onRetry={() => void handleManualRefresh()}
            retrying={refreshing}
            retryLabel="重试刷新"
            retryingLabel="正在刷新…"
            retryTestId="dm-channel-error-retry-btn"
          />
        )}
        <section
          id="hostMeta"
          className="hg-status-strip hg-dm-status-strip tabular-nums"
          aria-label="设备运行状态"
          aria-live="polite"
          data-testid="dm-status-strip"
        >
          <span className="hg-status-chip">主机：{live?.hostname || 'Xiaomi-NAS'}</span>
          <span className="hg-status-chip">内核：{live?.kernel || 'Linux'}</span>
          <span className="hg-status-chip">已运行：{formatUptimeZh(live?.uptimeSec)}</span>
          <span id="updatedAtBadge" className="hg-status-chip hg-dm-freshness-tag">
            {liveError
              ? `整机指标暂停更新 · ${live?.updatedAt ? `上次更新于 ${live.updatedAt}` : '等待重新连接'}`
              : live?.updatedAt ? `整机指标更新于 ${live.updatedAt}` : '正在同步整机指标…'}
          </span>
        </section>
        {/* Dynamic Top-Promotion: Render UPS Panel ABOVE overview grid when on battery or UNHEALTH */}
        {upsModel.promotedToTop && renderUpsSection('top-promoted')}

        {/* 6-Card Core Telemetry Bento Grid (UI_UX_DESIGN.md §7.2) */}
        <section className="hg-dm-bento-grid" aria-label="核心硬件与系统遥测概览">
          {/* Card 1: CPU */}
          <article className="hg-dm-metric-card">
            <div className="hg-dm-card-head">
              <span className="hg-dm-card-label">CPU 处理器负载</span>
              <span className="hg-dm-card-icon" aria-hidden="true">
                <HyperGlassIcon name="cpu-chip" size={18} />
              </span>
            </div>
            <div id="cpuValue" className="hg-dm-card-value tabular-nums">
              {cpuPercent !== null ? `${cpuPercent.toFixed(1)}%` : '不可用'}
            </div>
            <div id="cpuSub" className="hg-dm-card-sub tabular-nums">
              {cpuSubText}
            </div>
            <ProgressBar
              barId="cpuBar"
              spec={{ kind: 'capacity', percent: cpuPercent, resourceKind: 'cpu' }}
              ariaLabel="CPU 处理器负载百分比"
            />
          </article>

          {/* Card 2: Memory */}
          <article className="hg-dm-metric-card">
            <div className="hg-dm-card-head">
              <span className="hg-dm-card-label">系统内存与 Swap</span>
              <span className="hg-dm-card-icon" aria-hidden="true">
                <HyperGlassIcon name="memory-dimm" size={18} />
              </span>
            </div>
            <div id="memValue" className="hg-dm-card-value tabular-nums">
              {memPercent !== null ? `${memPercent.toFixed(1)}%` : '不可用'}
            </div>
            <div id="memSub" className="hg-dm-card-sub tabular-nums">
              {memSubText}
            </div>
            <ProgressBar
              barId="memBar"
              spec={{ kind: 'capacity', percent: memPercent, resourceKind: 'memory' }}
              ariaLabel="系统内存占用百分比"
            />
          </article>

          {/* Card 3: Storage Pool */}
          <article className="hg-dm-metric-card">
            <div className="hg-dm-card-head">
              <span className="hg-dm-card-label">存储池容量</span>
              <span className="hg-dm-card-icon" aria-hidden="true">
                <HyperGlassIcon name="storage-pool" size={18} />
              </span>
            </div>
            <div id="storageValue" className="hg-dm-card-value tabular-nums">
              {storagePercent !== null ? `${storagePercent.toFixed(1)}%` : '不可用'}
            </div>
            <div id="storageSub" className="hg-dm-card-sub tabular-nums">
              {storageSubText}
            </div>
            <ProgressBar
              barId="storageBar"
              spec={{ kind: 'capacity', percent: storagePercent, resourceKind: 'storage' }}
              ariaLabel="存储池容量占用百分比"
            />
          </article>

          {/* Card 4: Network Throughput */}
          <article className="hg-dm-metric-card">
            <div className="hg-dm-card-head">
              <span className="hg-dm-card-label">双工网络吞吐</span>
              <span className="hg-dm-card-icon" aria-hidden="true">
                <HyperGlassIcon name="net-duplex" size={18} />
              </span>
            </div>
            <div id="netValue" className="hg-dm-card-value hg-dm-card-value-sm tabular-nums">
              {netValueText}
            </div>
            <div id="netSub" className="hg-dm-card-sub tabular-nums">
              {netSubText}
            </div>
          </article>

          {/* Card 5: Disk I/O Throughput */}
          <article className="hg-dm-metric-card">
            <div className="hg-dm-card-head">
              <span className="hg-dm-card-label">磁盘 I/O 吞吐</span>
              <span className="hg-dm-card-icon" aria-hidden="true">
                <HyperGlassIcon name="disk-io" size={18} />
              </span>
            </div>
            <div id="diskIoValue" className="hg-dm-card-value hg-dm-card-value-sm tabular-nums">
              {diskIoValueText}
            </div>
            <div id="diskIoSub" className="hg-dm-card-sub tabular-nums">
              {diskIoSubText}
            </div>
          </article>

          {/* Card 6: Thermal & System Summary */}
          <article className="hg-dm-metric-card">
            <div className="hg-dm-card-head">
              <span className="hg-dm-card-label">硬件温控与运行状态</span>
              <span className="hg-dm-card-icon" aria-hidden="true">
                <HyperGlassIcon name="thermometer" size={18} />
              </span>
            </div>
            <div id="sysSummaryValue" className="hg-dm-card-value hg-dm-card-value-sm tabular-nums">
              {resolveDeviceManagerSummaryValue(live, liveError, loadStatus)}
            </div>
            <div id="sysSummarySub" className="hg-dm-card-sub tabular-nums">
              最高温度 {maxTempText} · 平均 {avgTempText} · 风扇转速{' '}
              {fanReadings.length ? `${fanReadings.length} 路` : '暂无读数'}
            </div>
          </article>
        </section>

        {/* Normal State: Render UPS Panel BELOW overview grid when on AC Adapter and HEALTH */}
        {!upsModel.promotedToTop && renderUpsSection('normal')}
        {(hostChannel === 'desktop_micro_app' || hostChannel === 'lan_browser') && (
          <UpsMonitorConnection
            desktop={hostChannel === 'desktop_micro_app'} apiRoot={buildApiUrl(basePath, 'api/ups', context?.assetBase)}
            sessionToken={sessionToken} csrfToken={csrfToken} hidden={pageHidden} onReading={onMonitor}
          />
        )}

        {/* 24-Hour Historical Trend Interactive Chart */}
        <section className="hg-dm-panel" aria-label="24 小时历史趋势">
          <div className="hg-dm-panel-head">
            <div className="hg-dm-panel-title-wrap">
              <span className="hg-dm-section-icon" aria-hidden="true">
                <HyperGlassIcon name="plugin-monitoring" size={18} />
              </span>
              <div>
                <h2 className="hg-dm-panel-title">24 小时历史趋势</h2>
              </div>
            </div>
            <span id="historyMeta" className="hg-dm-cache-tag tabular-nums">
              每分钟记录 1 个采样点（最多保留 {details?.history?.maxPoints ?? 1440} 点）
            </span>
          </div>

          <InteractiveChart
            points={details?.history?.points ?? EMPTY_HISTORY_POINTS}
            activeMetric={activeMetric}
            onMetricChange={setActiveMetric}
            intervalSec={details?.history?.intervalSec ?? 60}
            maxPoints={details?.history?.maxPoints ?? 1440}
          />
        </section>

        {/* SMART Physical Drives & Standby Protection */}
        <section className="hg-dm-panel" aria-label="物理硬盘与 SMART 健康">
          <div className="hg-dm-panel-head">
            <div className="hg-dm-panel-title-wrap">
              <span className="hg-dm-section-icon" aria-hidden="true">
                <HyperGlassIcon name="drive-smart" size={18} />
              </span>
              <div>
                <h2 className="hg-dm-panel-title">物理硬盘与 SMART 健康（休眠保护）</h2>
              </div>
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <span id="drivesMeta" className="hg-dm-cache-tag tabular-nums">
                {drivesHeaderLabel}
              </span>
              <button
                type="button"
                id="smartSchedulerToggle"
                className="hg-dm-btn-sm"
                aria-expanded={schedulerOpen}
                onClick={() => setSchedulerOpen((v) => !v)}
              >
                {schedulerOpen ? '收起定时计划' : '定时自检计划'}
              </button>
            </div>
          </div>

          <div id="drivesList" className="hg-dm-drives-grid">
            {driveModels.length === 0 ? (
              <div className="hg-dm-empty-box">
                {details === null || details.drives === undefined
                  ? '正在读取物理磁盘 SMART 状态…'
                  : details.drives.available === false
                    ? '未检测到物理磁盘或当前环境不支持 lsblk / smartctl'
                    : '暂无匹配的物理磁盘'}
              </div>
            ) : (
              driveModels.map((drv) => {
                const activeTest = activeSmartTests[drv.device];
                const driveHistory = smartTestHistory.filter((h) => h.device === drv.device).slice(0, 3);
                const isBusy = Boolean(smartActionBusy[drv.device]);
                const wakeConfirm =
                  pendingWakeConfirm && pendingWakeConfirm.device === drv.device ? pendingWakeConfirm : null;
                return (
                <article
                  key={drv.device}
                  className={`hg-dm-drive-card${drv.standby ? ' is-standby' : ''}`}
                >
                  <div className="hg-dm-drive-head">
                    <div className="hg-dm-drive-title-group">
                      <span className="hg-dm-drive-dev tabular-nums">{drv.device}</span>
                      <strong className="hg-dm-drive-model">{drv.model}</strong>
                    </div>
                    <span className={`hg-dm-status-pill hg-pill-${drv.badgeTone}`}>
                      {drv.standby && <HyperGlassIcon name="standby-moon" size={13} />}
                      <span>{drv.badgeLabel}</span>
                    </span>
                  </div>

                  <div className="hg-dm-drive-meta tabular-nums">
                    <span>{drv.capacityText}</span>
                    <span>·</span>
                    <span>{drv.mediaTypeText}</span>
                    <span>·</span>
                    <span>{drv.serialText}</span>
                  </div>

                  {drv.standbyNotice ? (
                    <div className="hg-dm-standby-banner">
                      <HyperGlassIcon name="standby-moon" size={15} />
                      <span>{drv.standbyNotice}</span>
                    </div>
                  ) : (
                    <div className="hg-dm-drive-stats tabular-nums">
                      <div className="hg-dm-drive-stat">
                        <span>盘体温度</span>
                        <strong>{drv.temperatureText}</strong>
                      </div>
                      <div className="hg-dm-drive-stat">
                        <span>通电时长</span>
                        <strong>{drv.powerOnHoursText}</strong>
                      </div>
                      <div className="hg-dm-drive-stat">
                        <span>重映射扇区</span>
                        <strong className={drv.hasSectorWarning ? 'hg-tone-warn' : ''}>
                          {drv.reallocatedText}
                        </strong>
                      </div>
                      <div className="hg-dm-drive-stat">
                        <span>待映射/不可纠错</span>
                        <strong className={drv.hasSectorWarning ? 'hg-tone-warn' : ''}>
                          {drv.pendingText} / {drv.uncorrectableText}
                        </strong>
                      </div>
                      <div className="hg-dm-drive-stat">
                        <span>CRC 通信错误</span>
                        <strong>{drv.crcErrorsText}</strong>
                      </div>
                    </div>
                  )}

                  {activeTest && (
                    <div className="hg-dm-test-progress">
                      <div className="hg-dm-test-progress-head tabular-nums">
                        <strong>
                          正在执行 {activeTest.testType === 'short' ? '快速自检' : '扩展自检'}（{activeTest.progressPercent}%）
                        </strong>
                        <span>预计剩余 {formatRemainingDurationZh(activeTest.remainingSec)}</span>
                      </div>
                      <ProgressBar
                        ariaLabel={`${drv.device} SMART 自检进度`}
                        spec={{
                          kind: 'task',
                          percent: activeTest.progressPercent,
                          phase: 'running',
                        }}
                      />
                    </div>
                  )}

                  {wakeConfirm && (
                    <div className="hg-dm-wake-confirm" role="alert">
                      <span>
                        {wakeConfirm.powerState === 'unknown'
                          ? `硬盘 ${drv.device} 当前电源状态未知（可能处于休眠态）。启动${wakeConfirm.action === 'short' ? '快速' : '扩展'}自检可能唤醒磁盘，是否确认继续？`
                          : `硬盘 ${drv.device} 当前处于休眠态。启动${wakeConfirm.action === 'short' ? '快速' : '扩展'}自检将唤醒磁盘，是否确认继续？`}
                      </span>
                      <div className="hg-dm-wake-confirm-actions">
                        <button
                          type="button"
                          className="hg-dm-btn-sm is-primary"
                          disabled={isBusy}
                          onClick={() =>
                            void handleSmartTestAction(drv.device, wakeConfirm.action, {
                              confirmWake: true,
                              isStandby: drv.standby,
                            })
                          }
                        >
                          {wakeConfirm.powerState === 'unknown' ? '确认继续并开始自检' : '确认唤醒并开始自检'}
                        </button>
                        <button
                          type="button"
                          className="hg-dm-btn-sm"
                          disabled={isBusy}
                          onClick={() => setPendingWakeConfirm(null)}
                        >
                          取消
                        </button>
                      </div>
                    </div>
                  )}

                  <div className="hg-dm-drive-actions">
                    {activeTest ? (
                      <button
                        type="button"
                        className="hg-dm-btn-sm is-danger"
                        disabled={isBusy}
                        onClick={() => void handleSmartTestAction(drv.device, 'abort')}
                      >
                        中止自检
                      </button>
                    ) : (
                      <>
                        <button
                          type="button"
                          className="hg-dm-btn-sm"
                          disabled={isBusy}
                          onClick={() =>
                            void handleSmartTestAction(drv.device, 'short', { isStandby: drv.standby })
                          }
                        >
                          快速自检
                        </button>
                        <button
                          type="button"
                          className="hg-dm-btn-sm"
                          disabled={isBusy}
                          onClick={() =>
                            void handleSmartTestAction(drv.device, 'long', { isStandby: drv.standby })
                          }
                        >
                          扩展自检
                        </button>
                      </>
                    )}
                  </div>

                  {driveHistory.length > 0 && (
                    <div className="hg-dm-test-history tabular-nums">
                      <strong>近期自检记录</strong>
                      {driveHistory.map((item) => (
                        <div key={item.id} className="hg-dm-test-history-row">
                          <span>
                            {item.testType === 'short' ? '快速' : '扩展'} ·{' '}
                            {item.source === 'scheduled' ? '定时' : '手动'} ·{' '}
                            {item.status === 'passed'
                              ? '通过'
                              : item.status === 'aborted'
                                ? '已中止'
                                : item.status === 'unknown'
                                  ? '结果未知'
                                  : '异常'}
                          </span>
                          <span>{formatWallClockTime(item.finishedAtMs, false)}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </article>
                );
              })
            )}
          </div>

          {schedulerOpen && (
            <div id="smartSchedulerPanel" className="hg-dm-subpanel" role="region" aria-label="SMART 定时自检计划">
              <div className="hg-dm-subpanel-head">
                <strong>SMART 定时自检计划</strong>
                <HyperGlassCheckbox
                  id="smartSkipStandby"
                  checked={scheduleDraft.skipStandby}
                  label="跳过休眠硬盘（不主动唤醒待机磁盘）"
                  onChange={(checked) => {
                    setScheduleDirty(true);
                    setScheduleDraft((prev) => ({ ...prev, skipStandby: checked }));
                  }}
                />
              </div>
              <div className="hg-dm-config-grid">
                {(
                  [
                    { key: 'quick', label: '快速自检（Quick Test）' },
                    { key: 'extended', label: '扩展自检（Extended Test）' },
                  ] as const
                ).map(({ key, label }) => {
                  const cfg = scheduleDraft[key];
                  return (
                    <div key={key} className="hg-dm-config-card">
                      <div className="hg-dm-config-row">
                        <HyperGlassCheckbox
                          id={`sched-${key}-enabled`}
                          checked={cfg.enabled}
                          label={<strong>{label}</strong>}
                          onChange={(checked) => {
                            setScheduleDirty(true);
                            setScheduleDraft((prev) => ({
                              ...prev,
                              [key]: { ...prev[key], enabled: checked },
                            }));
                          }}
                        />
                      </div>
                      <div className="hg-dm-config-row">
                        <label htmlFor={`sched-${key}-freq`}>周期</label>
                        <AdaptivePicker<SmartScheduleFrequency>
                          id={`sched-${key}-freq`}
                          ariaLabel={`${label}周期`}
                          sheetTitle={`选择${label}周期`}
                          variant="dual-line"
                          options={[
                            { value: 'daily', label: '每日' },
                            { value: 'weekly', label: '每周' },
                            { value: 'monthly', label: '每月' },
                          ]}
                          value={cfg.frequency}
                          onChange={(nextVal) => {
                            setScheduleDirty(true);
                            setScheduleDraft((prev) => ({
                              ...prev,
                              [key]: { ...prev[key], frequency: nextVal },
                            }));
                          }}
                        />
                      </div>
                      {cfg.frequency === 'weekly' && (
                        <div className="hg-dm-config-row">
                          <label htmlFor={`sched-${key}-dow`}>星期</label>
                          <AdaptivePicker<string>
                            id={`sched-${key}-dow`}
                            ariaLabel={`${label}星期`}
                            sheetTitle={`选择${label}星期`}
                            variant="dual-line"
                            options={['周一', '周二', '周三', '周四', '周五', '周六', '周日'].map(
                              (name, idx) => ({ value: String(idx), label: name }),
                            )}
                            value={String(cfg.dayOfWeek)}
                            onChange={(nextVal) => {
                              setScheduleDirty(true);
                              setScheduleDraft((prev) => ({
                                ...prev,
                                [key]: { ...prev[key], dayOfWeek: Number(nextVal) },
                              }));
                            }}
                          />
                        </div>
                      )}
                      {cfg.frequency === 'monthly' && (
                        <div className="hg-dm-config-row">
                          <label htmlFor={`sched-${key}-dom`}>每月日期</label>
                          <HyperGlassNumberInput
                            id={`sched-${key}-dom`}
                            aria-label={`${label}每月日期`}
                            min={1}
                            max={28}
                            value={cfg.dayOfMonth}
                            onChange={(raw) => {
                              setScheduleDirty(true);
                              setScheduleDraft((prev) => ({
                                ...prev,
                                [key]: { ...prev[key], dayOfMonth: Math.max(1, Math.min(28, Number(raw) || 1)) },
                              }));
                            }}
                          />
                        </div>
                      )}
                      <div className="hg-dm-config-row">
                        <label htmlFor={`sched-${key}-hour`}>执行时间（时:分）</label>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                          <HyperGlassNumberInput
                            id={`sched-${key}-hour`}
                            aria-label={`${label}小时`}
                            min={0}
                            max={23}
                            stepper={false}
                            value={cfg.hour}
                            onChange={(raw) => {
                              setScheduleDirty(true);
                              setScheduleDraft((prev) => ({
                                ...prev,
                                [key]: { ...prev[key], hour: Math.max(0, Math.min(23, Number(raw) || 0)) },
                              }));
                            }}
                          />
                          <span>:</span>
                          <HyperGlassNumberInput
                            id={`sched-${key}-min`}
                            aria-label={`${label}分钟`}
                            min={0}
                            max={59}
                            stepper={false}
                            value={cfg.minute}
                            onChange={(raw) => {
                              setScheduleDirty(true);
                              setScheduleDraft((prev) => ({
                                ...prev,
                                [key]: { ...prev[key], minute: Math.max(0, Math.min(59, Number(raw) || 0)) },
                              }));
                            }}
                          />
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
              <div className="hg-dm-drive-actions">
                <button
                  type="button"
                  id="saveSmartScheduleBtn"
                  className="hg-dm-btn-sm is-primary"
                  disabled={scheduleSaving}
                  onClick={() => void handleSaveSchedule()}
                >
                  {scheduleSaving ? '正在保存…' : '保存定时计划'}
                </button>
              </div>
            </div>
          )}
        </section>

        {/* Hardware Temperatures & Cooling Fans */}
        <section className="hg-dm-panel" aria-label="硬件温度与风扇转速">
          <div className="hg-dm-panel-head">
            <div className="hg-dm-panel-title-wrap">
              <span className="hg-dm-section-icon" aria-hidden="true">
                <HyperGlassIcon name="cooling-fan" size={18} />
              </span>
              <div>
                <h2 className="hg-dm-panel-title">硬件温度与风扇转速</h2>
              </div>
            </div>
            <span id="sensorBadge" className="hg-dm-cache-tag tabular-nums">
              最高 {maxTempText} · 平均 {avgTempText}
            </span>
          </div>

          <div className="hg-dm-sensor-columns">
            <div>
              <h3 className="hg-dm-subhead">
                <HyperGlassIcon name="thermometer" size={15} />
                <span>温度探头 ({live?.sensors?.temperatures?.length ?? 0})</span>
              </h3>
              <div id="tempList" className="hg-dm-sensor-list">
                {(live?.sensors?.temperatures ?? []).length === 0 ? (
                  <div className="hg-dm-empty-box">未检测到温度传感器通道</div>
                ) : (
                  (live?.sensors?.temperatures ?? []).map((t, idx) => {
                    const hasCelsius =
                      typeof t.celsius === 'number' && Number.isFinite(t.celsius);
                    const warn = hasCelsius && t.celsius >= 70 && t.celsius < 85;
                    const danger = hasCelsius && t.celsius >= 85;
                    const toneClass = danger
                      ? 'hg-tone-danger'
                      : warn
                        ? 'hg-tone-warn'
                        : 'hg-tone-ok';
                    return (
                      <div
                        key={t.id || `${t.source || 'temp'}:${t.label || 'sensor'}:${idx}`}
                        className="hg-dm-sensor-chip"
                      >
                        <span className="hg-dm-sensor-label">{t.label || t.id || `温度探头 ${idx + 1}`}</span>
                        <strong className={`hg-dm-sensor-val tabular-nums ${toneClass}`}>
                          {hasCelsius ? `${t.celsius.toFixed(1)}°C` : '—'}
                        </strong>
                      </div>
                    );
                  })
                )}
              </div>
            </div>

            <div>
              <h3 className="hg-dm-subhead">
                <HyperGlassIcon name="cooling-fan" size={15} />
                <span>风扇转速</span>
              </h3>
              <div id="fanList" className="hg-dm-sensor-list">
                {fanReadings.length === 0 ? (
                  <div className="hg-dm-empty-box">未获取到风扇转速</div>
                ) : (
                  fanReadings.map((f, idx) => (
                    <div
                      key={f.id || `${f.source || 'fan'}:${f.label || 'fan'}:${idx}`}
                      className="hg-dm-sensor-chip"
                    >
                      <span className="hg-dm-sensor-label">{f.label || f.id || `风扇 ${idx + 1}`}</span>
                      <strong className="hg-dm-sensor-val tabular-nums">{f.rpm} RPM</strong>
                    </div>
                  ))
                )}
              </div>
            </div>
          </div>
        </section>

        {/* Hardware Alert Rules & Proactive Notifications */}
        <section className="hg-dm-panel" aria-label="硬件告警规则与主动通知">
          <div className="hg-dm-panel-head">
            <div className="hg-dm-panel-title-wrap">
              <span className="hg-dm-section-icon" aria-hidden="true">
                <HyperGlassIcon name="thermometer" size={18} />
              </span>
              <div>
                <h2 className="hg-dm-panel-title">硬件告警规则与 Hub 通知</h2>
              </div>
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <span id="alertStatusMeta" className="hg-dm-cache-tag tabular-nums">
                {activeAlerts.length > 0 ? `当前 ${activeAlerts.length} 项活跃告警` : '所有监控阈值正常'}
              </span>
              <button
                type="button"
                id="alertRulesToggle"
                className="hg-dm-btn-sm"
                aria-expanded={alertRulesOpen}
                onClick={() => setAlertRulesOpen((v) => !v)}
              >
                {alertRulesOpen ? '收起告警规则' : '配置告警规则'}
              </button>
            </div>
          </div>

          {activeAlerts.length > 0 && (
            <div className="hg-dm-alert-banners" role="alert">
              {activeAlerts.map((al) => (
                <div
                  key={al.key}
                  className={`hg-dm-alert-banner ${al.severity === 'critical' ? 'is-critical' : 'is-warning'}`}
                >
                  <strong>{al.title}</strong>
                  <span className="tabular-nums">{al.detail}</span>
                </div>
              ))}
            </div>
          )}

          {alertRulesOpen && (
            <div id="alertRulesPanel" className="hg-dm-subpanel" style={{ marginTop: 0 }}>
              <div className="hg-dm-config-grid">
                {(
                  [
                    { key: 'driveTemp', label: '硬盘温度 (°C)', min: 20, max: 100 },
                    { key: 'sensorTemp', label: '系统温度传感器 (°C)', min: 30, max: 120 },
                    { key: 'badSectors', label: '坏道扇区总数', min: 1, max: 100000 },
                    { key: 'storageUsage', label: '/nas/pool0 存储占用 (%)', min: 10, max: 100 },
                  ] as const
                ).map(({ key, label, min, max }) => {
                  const r = alertDraft.rules[key];
                  return (
                    <div key={key} className="hg-dm-config-card">
                      <div className="hg-dm-config-row">
                        <HyperGlassCheckbox
                          id={`alert-${key}-en`}
                          checked={r.enabled}
                          label={<strong>{label}</strong>}
                          onChange={(checked) => {
                            setAlertDirty(true);
                            setAlertDraft((prev) => ({
                              ...prev,
                              rules: { ...prev.rules, [key]: { ...prev.rules[key], enabled: checked } },
                            }));
                          }}
                        />
                      </div>
                      <div className="hg-dm-config-row">
                        <label htmlFor={`alert-${key}-warn`}>警告阈值</label>
                        <HyperGlassNumberInput
                          id={`alert-${key}-warn`}
                          aria-label={`${label}警告阈值`}
                          min={min}
                          max={max}
                          value={r.warn}
                          onChange={(raw) => {
                            setAlertDirty(true);
                            setAlertDraft((prev) => ({
                              ...prev,
                              rules: { ...prev.rules, [key]: { ...prev.rules[key], warn: Number(raw) } },
                            }));
                          }}
                        />
                      </div>
                      <div className="hg-dm-config-row">
                        <label htmlFor={`alert-${key}-crit`}>严重阈值</label>
                        <HyperGlassNumberInput
                          id={`alert-${key}-crit`}
                          aria-label={`${label}严重阈值`}
                          min={min}
                          max={max}
                          value={r.critical}
                          onChange={(raw) => {
                            setAlertDirty(true);
                            setAlertDraft((prev) => ({
                              ...prev,
                              rules: { ...prev.rules, [key]: { ...prev.rules[key], critical: Number(raw) } },
                            }));
                          }}
                        />
                      </div>
                    </div>
                  );
                })}
              </div>

              <div className="hg-dm-config-card">
                <div className="hg-dm-config-row">
                  <HyperGlassCheckbox
                    id="alert-smartHealth-en"
                    checked={alertDraft.rules.smartHealth.enabled}
                    label={<strong>SMART 整体健康检测失败即刻告警</strong>}
                    onChange={(checked) => {
                      setAlertDirty(true);
                      setAlertDraft((prev) => ({
                        ...prev,
                        rules: { ...prev.rules, smartHealth: { enabled: checked } },
                      }));
                    }}
                  />
                </div>
                <div className="hg-dm-config-row">
                  <label htmlFor="alert-cooldown-sec">同规则告警冷却窗口（秒，60–86400）</label>
                  <HyperGlassNumberInput
                    id="alert-cooldown-sec"
                    aria-label="同规则告警冷却窗口"
                    min={60}
                    max={86400}
                    value={alertDraft.cooldownSec}
                    onChange={(raw) => {
                      setAlertDirty(true);
                      setAlertDraft((prev) => ({ ...prev, cooldownSec: Math.round(Number(raw) || 60) }));
                    }}
                  />
                </div>
                <div className="hg-dm-config-row">
                  <HyperGlassCheckbox
                    id="alert-webhook-en"
                    checked={alertDraft.webhook.enabled}
                    label="启用外部 Webhook 通知（仅支持 HTTP/HTTPS）"
                    onChange={(checked) => {
                      setAlertDirty(true);
                      setAlertDraft((prev) => ({
                        ...prev,
                        webhook: { ...prev.webhook, enabled: checked },
                      }));
                    }}
                  />
                </div>
                <div className="hg-dm-config-row">
                  <label htmlFor="alert-webhook-url">Webhook 地址</label>
                  <input
                    id="alert-webhook-url"
                    type="url"
                    placeholder="https://example.com/webhook"
                    className="hg-dm-input hg-dm-input-url"
                    value={alertDraft.webhook.url}
                    onChange={(e) => {
                      setAlertDirty(true);
                      setAlertDraft((prev) => ({
                        ...prev,
                        webhook: { ...prev.webhook, url: e.target.value },
                      }));
                    }}
                  />
                </div>
              </div>

              <div className="hg-dm-drive-actions">
                <button
                  type="button"
                  id="saveAlertRulesBtn"
                  className="hg-dm-btn-sm is-primary"
                  disabled={alertSaving}
                  onClick={() => void handleSaveAlertRules()}
                >
                  {alertSaving ? '正在保存…' : '保存告警规则'}
                </button>
              </div>
            </div>
          )}

          {recentAlertEvents.length > 0 && (
            <div className="hg-dm-test-history tabular-nums" style={{ marginTop: 10 }}>
              <strong>近期告警记录</strong>
              {recentAlertEvents.slice(0, 5).map((ev) => (
                <div key={ev.id} className="hg-dm-test-history-row">
                  <span>{ev.title} — {ev.detail}</span>
                  <span>{formatWallClockTime(ev.timestampMs, true)}</span>
                </div>
              ))}
            </div>
          )}
        </section>

        {/* Docker Container Status & Resource Overview */}
        <section className="hg-dm-panel" aria-label="Docker 容器状态与资源占用">
          <div className="hg-dm-panel-head">
            <div className="hg-dm-panel-title-wrap">
              <span className="hg-dm-section-icon" aria-hidden="true">
                <HyperGlassIcon name="plugin-container" size={18} />
              </span>
              <div>
                <h2 className="hg-dm-panel-title">Docker 容器状态与资源占用</h2>
              </div>
            </div>
            <span id="dockerMeta" className="hg-dm-cache-tag tabular-nums">
              {dockerHeaderLabel}
            </span>
          </div>

          <div id="dockerSummary" className="hg-dm-docker-summary tabular-nums">
            {details?.docker?.available === false ? (
              <span>
                Docker 状态不可用：{details.docker.error || '守护进程未运行或无访问权限'}
              </span>
            ) : (
              <>
                <span>引擎版本：{details?.docker?.version || 'Docker Engine'}</span>
                <span>·</span>
                <span>总计 {details?.docker?.counts?.total ?? containerModels.length} 个容器</span>
                <span>·</span>
                <span className="hg-tone-ok">
                  运行中 {details?.docker?.counts?.running ?? 0}
                </span>
                <span>·</span>
                <span>已停止 {details?.docker?.counts?.exited ?? 0}</span>
              </>
            )}
          </div>

          <div id="dockerList" className="hg-dm-docker-list">
            {containerModels.length === 0 ? (
              <div className="hg-dm-empty-box">
                {details === null || details.docker === undefined
                  ? '正在读取 Docker 容器状态…'
                  : details.docker.available === false
                    ? '当前未读取到容器列表'
                    : '当前没有创建的 Docker 容器'}
              </div>
            ) : (
              containerModels.map((cnt) => (
                <article
                  key={cnt.id}
                  className={`hg-dm-docker-row${cnt.isProtectedSystem ? ' is-system' : ''}`}
                >
                  <div className="hg-dm-docker-main">
                    <div className="hg-dm-docker-title-row">
                      <strong className="hg-dm-docker-name">{cnt.name}</strong>
                      <span className={`hg-dm-status-pill hg-pill-${cnt.stateTone}`}>
                        {cnt.stateLabel}
                      </span>
                      {cnt.systemBadgeLabel && (
                        <span className="hg-dm-status-pill hg-pill-system">
                          <HyperGlassIcon name="shield-check" size={13} />
                          <span>{cnt.systemBadgeLabel}</span>
                        </span>
                      )}
                    </div>
                    <div className="hg-dm-docker-meta tabular-nums">
                      <span>镜像：{cnt.image}</span>
                      <span>·</span>
                      <span>状态：{cnt.statusText}</span>
                      {cnt.portsText && cnt.portsText !== '无端口映射' && (
                        <>
                          <span>·</span>
                          <span>端口：{cnt.portsText}</span>
                        </>
                      )}
                    </div>
                  </div>

                  {cnt.statsSummary ? (
                    <div className="hg-dm-docker-stats tabular-nums">
                      <div className="hg-dm-docker-stat-cell">
                        <span>CPU</span>
                        <strong>{cnt.statsSummary.cpu}</strong>
                      </div>
                      <div className="hg-dm-docker-stat-cell">
                        <span>内存</span>
                        <strong>{cnt.statsSummary.memory}</strong>
                      </div>
                      <div className="hg-dm-docker-stat-cell">
                        <span>I/O 流量</span>
                        <strong>{cnt.statsSummary.io}</strong>
                      </div>
                      <div className="hg-dm-docker-stat-cell">
                        <span>PIDs</span>
                        <strong>{cnt.statsSummary.pids}</strong>
                      </div>
                    </div>
                  ) : (
                    <div className="hg-dm-docker-stopped-note">
                      容器未运行 · 不采集实时 CPU/内存开销
                    </div>
                  )}
                </article>
              ))
            )}
          </div>
        </section>
      </main>
    </>
  );

  return (
    <div
      ref={shellRef}
      className="hg-app-shell hg-dm-workbench"
      data-page-hidden={pageHidden ? 'true' : 'false'}
      data-host-channel={hostChannel}
    >
      {hostChannel === 'desktop_micro_app' ? (
        <div className="hg-desktop-scrollport" data-hg-scroll-container="true">
          {shellContent}
        </div>
      ) : (
        shellContent
      )}

      <NotificationToastHost id="toastBanner" />
    </div>
  );
};

export const DeviceManagerApp: React.FC<{
  context?: DeviceManagerMountContext;
}> = ({ context }) => {
  const basePath = useMemo(
    () => resolveDeviceManagerBasePath(context?.basePath, context?.shadowHost),
    [context?.basePath, context?.shadowHost],
  );
  const marketPath = useMemo(
    () => resolveDeviceManagerMarketPath(context?.marketPath, basePath, context?.shadowHost),
    [context?.marketPath, basePath, context?.shadowHost],
  );
  return (
    <ThemeProvider themeTarget={context?.shadowHost}>
      <NotificationCenterProvider
        ownerPluginId="devicemanager"
        ownerLabel="设备管家"
        hubBasePrefix={marketPath}
        assetBase={context?.assetBase}
        toastElementId="toastBanner"
        registerGlobalToast={!context?.shadowHost}
        renderToast={false}
      >
        <DeviceManagerWorkbench context={context} />
      </NotificationCenterProvider>
    </ThemeProvider>
  );
};

/**
 * Mounts the React HyperGlass DeviceManagerApp inside either the standalone document
 * or an embedded ShadowRoot (such as Hub Store `#managedPluginView`), returning a
 * deterministic `stop()` cleanup function.
 */
export function mountHyperGlassDeviceManager(
  root: Document | ShadowRoot | HTMLElement,
  context: DeviceManagerMountContext = {},
): () => void {
  const container =
    root instanceof HTMLElement
      ? root
      : (root.querySelector('.dm-shell') as HTMLElement | null);

  if (!container) {
    return () => {};
  }

  const shadowHost =
    typeof ShadowRoot !== 'undefined' && root instanceof ShadowRoot ? root : null;

  const reactRoot: Root = createRoot(container);
  reactRoot.render(
    <React.StrictMode>
      <DeviceManagerApp context={{ ...context, shadowHost }} />
    </React.StrictMode>,
  );

  return () => {
    reactRoot.unmount();
  };
}

export function registerGlobalDeviceManagerMount(): void {
  type DmRegistryGlobal = {
    __HyperGlassDeviceManagerMount?: typeof mountHyperGlassDeviceManager;
    XiaomiNasPluginUI?: Record<string, { mount: typeof mountHyperGlassDeviceManager }>;
    rawWindow?: DmRegistryGlobal;
    proxyWindow?: DmRegistryGlobal;
  };
  const targets: Array<DmRegistryGlobal | undefined> = [];
  if (typeof globalThis !== 'undefined') {
    targets.push(globalThis as unknown as DmRegistryGlobal);
  }
  if (typeof window !== 'undefined') {
    const winObj = window as unknown as DmRegistryGlobal;
    targets.push(winObj);
    try {
      if (winObj.rawWindow) targets.push(winObj.rawWindow);
      if (winObj.proxyWindow) targets.push(winObj.proxyWindow);
    } catch {
      // Ignore sandbox bridge getter errors
    }
  }
  const seen = new Set<DmRegistryGlobal>();
  for (const g of targets) {
    if (!g || seen.has(g)) continue;
    seen.add(g);
    try {
      g.__HyperGlassDeviceManagerMount = mountHyperGlassDeviceManager;
      g.XiaomiNasPluginUI = g.XiaomiNasPluginUI ?? {};
      g.XiaomiNasPluginUI.devicemanager = { mount: mountHyperGlassDeviceManager };
    } catch {
      // Ignore read-only global realm errors
    }
  }
}

export default DeviceManagerApp;
