import {
  normalizeNotificationItem,
  normalizeNotificationList,
  resolveHubNotificationsBase,
  type NotificationItem,
  type NotificationPublishInput,
} from './notificationCenter';

export type NotificationHeaderBuilder = (
  includeJson: boolean,
  includeCsrf: boolean,
) => Record<string, string>;

export interface NotificationClientOptions {
  hubBasePrefix?: string | null;
  assetBase?: string | null;
  getHeaders?: NotificationHeaderBuilder;
  onAuthExpired?: (message: string) => void;
}

export interface NotificationListResponse {
  ok: boolean;
  notifications: NotificationItem[] | null;
  serverNowMs?: number;
  status?: number;
  unreachable?: boolean;
  error?: string;
}

export interface NotificationMutationResponse {
  ok: boolean;
  notification?: NotificationItem | null;
  notifications?: NotificationItem[] | null;
  dismissedCount?: number;
  removed?: boolean;
  conflict?: boolean;
  unreachable?: boolean;
  status?: number;
  error?: string;
}

function readStoredHubToken(kind: 'session' | 'csrf', prefixKey: string): string {
  if (typeof window === 'undefined') {
    return '';
  }
  try {
    return window.sessionStorage.getItem(`hg_${kind}:${prefixKey}`)?.trim() ?? '';
  } catch {
    return '';
  }
}

function writeStoredHubToken(kind: 'session' | 'csrf', prefixKey: string, value: string): void {
  if (typeof window === 'undefined' || !value) {
    return;
  }
  try {
    window.sessionStorage.setItem(`hg_${kind}:${prefixKey}`, value);
  } catch {
    // Ignore storage quota or private browsing errors
  }
}

export class NotificationClient {
  private prefixKey = '/';
  private notificationsBase = './api/notifications';
  private cancelDownloadUrl = './api/install/cancel';
  private cancelBatchUpdateUrl = './api/updates/batch/cancel';
  private cachedSessionToken = '';
  private cachedCsrfToken = '';
  private getHeaders?: NotificationHeaderBuilder;
  private onAuthExpired?: (message: string) => void;

  constructor(options: NotificationClientOptions = {}) {
    this.configure(options);
  }

  configure(options: NotificationClientOptions): void {
    const resolved = resolveHubNotificationsBase(options.hubBasePrefix, options.assetBase);
    if (resolved.prefixKey !== this.prefixKey) {
      this.cachedSessionToken = readStoredHubToken('session', resolved.prefixKey);
      this.cachedCsrfToken = readStoredHubToken('csrf', resolved.prefixKey);
    } else {
      if (!this.cachedSessionToken) {
        this.cachedSessionToken = readStoredHubToken('session', resolved.prefixKey);
      }
      if (!this.cachedCsrfToken) {
        this.cachedCsrfToken = readStoredHubToken('csrf', resolved.prefixKey);
      }
    }
    this.prefixKey = resolved.prefixKey;
    this.notificationsBase = resolved.notificationsBase;
    this.cancelDownloadUrl = resolved.cancelDownloadUrl;
    this.cancelBatchUpdateUrl = resolved.cancelBatchUpdateUrl;
    this.getHeaders = options.getHeaders;
    this.onAuthExpired = options.onAuthExpired;
  }

  private buildRequestHeaders(includeJson: boolean, includeCsrf: boolean): Record<string, string> {
    const headers: Record<string, string> = this.getHeaders
      ? { ...this.getHeaders(includeJson, includeCsrf) }
      : {};
    if (includeJson && !headers['Content-Type']) {
      headers['Content-Type'] = 'application/json';
    }
    if (!headers['X-Hub-Session']) {
      const session = this.cachedSessionToken || readStoredHubToken('session', this.prefixKey);
      if (session) {
        headers['X-Hub-Session'] = session;
      }
    }
    if (includeCsrf && !headers['X-CSRF-Token']) {
      const csrf = this.cachedCsrfToken || readStoredHubToken('csrf', this.prefixKey);
      if (csrf) {
        headers['X-CSRF-Token'] = csrf;
      }
    }
    return headers;
  }

  private ingestTokens(body: Record<string, unknown> | null): void {
    if (!body) {
      return;
    }
    if (typeof body.sessionToken === 'string' && body.sessionToken.trim()) {
      this.cachedSessionToken = body.sessionToken.trim();
      writeStoredHubToken('session', this.prefixKey, this.cachedSessionToken);
    }
    if (typeof body.csrfToken === 'string' && body.csrfToken.trim()) {
      this.cachedCsrfToken = body.csrfToken.trim();
      writeStoredHubToken('csrf', this.prefixKey, this.cachedCsrfToken);
    }
  }

  async fetchList(signal?: AbortSignal): Promise<NotificationListResponse> {
    if (typeof fetch !== 'function') {
      return { ok: false, notifications: null, unreachable: true };
    }
    try {
      const resp = await fetch(this.notificationsBase, {
        method: 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: this.buildRequestHeaders(false, false),
        signal,
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      this.ingestTokens(body);
      if (resp.status === 401) {
        const err = typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新验证管理员身份';
        this.onAuthExpired?.(err);
        return { ok: false, notifications: null, status: 401, error: err };
      }
      if (resp.status === 404) {
        return { ok: false, notifications: null, status: 404, unreachable: true };
      }
      if (!resp.ok || !body?.ok || !Array.isArray(body.notifications)) {
        return {
          ok: false,
          notifications: null,
          status: resp.status,
          error: typeof body?.error === 'string' ? body.error : undefined,
        };
      }
      return {
        ok: true,
        notifications: normalizeNotificationList(body.notifications),
        serverNowMs: typeof body.serverNowMs === 'number' ? body.serverNowMs : undefined,
      };
    } catch {
      return { ok: false, notifications: null, unreachable: true };
    }
  }

  private async postJson(
    url: string,
    payload: Record<string, unknown>,
    allowTokenRetry = true,
  ): Promise<{
    ok: boolean;
    status?: number;
    unreachable?: boolean;
    body: Record<string, unknown> | null;
  }> {
    if (typeof fetch !== 'function') {
      return { ok: false, unreachable: true, body: null };
    }
    try {
      const resp = await fetch(url, {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: this.buildRequestHeaders(true, true),
        body: JSON.stringify(payload),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if ((resp.status === 401 || resp.status === 403) && allowTokenRetry) {
        const refreshed = await this.fetchList();
        if (refreshed.ok) {
          return this.postJson(url, payload, false);
        }
      }
      if (resp.status === 401) {
        const err = typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新验证管理员身份';
        this.onAuthExpired?.(err);
      }
      return {
        ok: resp.ok && Boolean(body?.ok),
        status: resp.status,
        unreachable: resp.status === 404,
        body,
      };
    } catch {
      return { ok: false, unreachable: true, body: null };
    }
  }

  async upsert(input: NotificationPublishInput): Promise<NotificationMutationResponse> {
    const payload: Record<string, unknown> = {
      id: input.id,
      ownerPluginId: input.ownerPluginId || 'hub',
      ownerLabel: input.ownerLabel || '插件中心',
      title: input.title,
      status: input.status,
      stage: input.stage ?? '',
      progressMode: input.progressMode ?? (input.percent != null ? 'determinate' : 'indeterminate'),
      percent: input.percent ?? null,
      detail: input.detail ?? '',
      error: input.error ?? null,
      actionKind: input.actionKind ?? null,
      actionTarget: input.actionTarget ?? null,
      linkAction: input.linkAction ?? null,
      testId: input.testId ?? null,
      leaseMs: input.leaseMs ?? null,
    };
    const res = await this.postJson(`${this.notificationsBase}/upsert`, payload);
    return {
      ok: res.ok,
      status: res.status,
      unreachable: res.unreachable,
      notification: res.body?.notification ? normalizeNotificationItem(res.body.notification) : null,
      notifications: Array.isArray(res.body?.notifications)
        ? normalizeNotificationList(res.body.notifications)
        : null,
      error: typeof res.body?.error === 'string' ? res.body.error : undefined,
    };
  }

  async heartbeat(id: string, ownerPluginId: string): Promise<{ ok: boolean; alive: boolean }> {
    const res = await this.postJson(`${this.notificationsBase}/heartbeat`, {
      id,
      ownerPluginId,
    });
    return {
      ok: res.ok,
      alive: res.ok && res.body?.alive === true,
    };
  }

  async remove(id: string, ownerPluginId: string): Promise<NotificationMutationResponse> {
    const res = await this.postJson(`${this.notificationsBase}/remove`, {
      id,
      ownerPluginId,
    });
    return {
      ok: res.ok,
      status: res.status,
      unreachable: res.unreachable,
      removed: res.body?.removed === true,
      notifications: Array.isArray(res.body?.notifications)
        ? normalizeNotificationList(res.body.notifications)
        : null,
      error: typeof res.body?.error === 'string' ? res.body.error : undefined,
    };
  }

  async dismiss(opts: { id?: string; clearFinished?: boolean }): Promise<NotificationMutationResponse> {
    const payload: Record<string, unknown> = {};
    if (opts.id !== undefined) {
      payload.id = opts.id;
    }
    if (opts.clearFinished !== undefined) {
      payload.clearFinished = opts.clearFinished;
    }
    const res = await this.postJson(`${this.notificationsBase}/dismiss`, payload);
    return {
      ok: res.ok,
      status: res.status,
      unreachable: res.unreachable,
      conflict: res.status === 409,
      dismissedCount:
        typeof res.body?.dismissedCount === 'number' ? res.body.dismissedCount : undefined,
      notifications: Array.isArray(res.body?.notifications)
        ? normalizeNotificationList(res.body.notifications)
        : null,
      error: typeof res.body?.error === 'string' ? res.body.error : undefined,
    };
  }

  async cancelHubDownload(operationId: string): Promise<{ ok: boolean; error?: string }> {
    const res = await this.postJson(this.cancelDownloadUrl, { operationId });
    return {
      ok: res.ok,
      error: typeof res.body?.error === 'string' ? res.body.error : undefined,
    };
  }

  async cancelHubBatchUpdate(): Promise<{ ok: boolean; error?: string }> {
    const res = await this.postJson(this.cancelBatchUpdateUrl, {});
    return {
      ok: res.ok,
      error: typeof res.body?.error === 'string' ? res.body.error : undefined,
    };
  }
}
