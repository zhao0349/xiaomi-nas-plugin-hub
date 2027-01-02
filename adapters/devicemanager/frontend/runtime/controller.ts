import type { WorkbenchLoadStatus } from '../../../../frontend/src/components/WorkbenchErrorState';
import { mergeHistoryPoints, type HistoryPoint } from '../state/chartGeometry';
import type { UpsSnapshot } from '../state/hardwareModels';
import {
  acceptChannelResponse,
  canStartChannelPoll,
  completeChannelRequest,
  createPollingSequenceTracker,
  formatUptimeZh,
  invalidateChannelInFlight,
  issueChannelRequest,
  shouldReportChannelError,
  type PollingSequenceState,
} from '../state/pollingAndFormat';
import type {
  DetailsSnapshotPayload,
  DeviceManagerRuntimeController,
  DeviceManagerRuntimeEnv,
  LiveSnapshotPayload,
  TimedUps,
  UpsPolicySyncState,
  UpsReadings,
  UpsSource,
} from './types';

const UPS_SAMPLE_TTL_MS = 3500;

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
  }): Promise<boolean> => {
    const pointsAtRequest = acceptedHistoryPoints;
    const relPath =
      !options?.fullHistory && historyCursor
        ? `api/details?historyCursor=${encodeURIComponent(historyCursor)}`
        : 'api/details';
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
      fetchDetails({ force: true, fullHistory: true }),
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
