import type { NvrMediaSessionState } from './nvrState';
import { workbenchApiPost, type WorkbenchRuntimeContext } from '../../../../frontend/src/lib/workbenchClient';

export interface NvrMediaSessionManagerOptions {
  refreshLeadMs?: number;
  nowMs?: () => number;
  requestSession?: (
    ctx: WorkbenchRuntimeContext,
  ) => Promise<{ ok: boolean; data: Omit<NvrMediaSessionState, 'issuedAtMs'> | null; error: string | null }>;
}

export class NvrMediaSessionManager {
  private session: NvrMediaSessionState | null = null;
  private contextKey: string | null = null;
  private generation = 0;
  private inFlight: Promise<NvrMediaSessionState | null> | null = null;
  private readonly refreshLeadMs: number;
  private readonly nowMs: () => number;
  private readonly requestSession: NonNullable<NvrMediaSessionManagerOptions['requestSession']>;

  constructor(options: NvrMediaSessionManagerOptions = {}) {
    this.refreshLeadMs = options.refreshLeadMs ?? 60_000;
    this.nowMs = options.nowMs ?? (() => performance.now());
    this.requestSession =
      options.requestSession ??
      (async (ctx) => {
        const res = await workbenchApiPost<{
          expiresAt?: number;
          ttlSec?: number;
          mediaBasePath?: string;
        }>(ctx, '/api/media/session', {}, { credentials: 'include', timeoutMs: 8000 });
        if (!res.ok || !res.data || typeof res.data.expiresAt !== 'number') {
          return {
            ok: false,
            data: null,
            error: res.error || '未能申请媒体播放凭据',
          };
        }
        return {
          ok: true,
          data: {
            expiresAt: res.data.expiresAt,
            ttlSec: typeof res.data.ttlSec === 'number' ? res.data.ttlSec : 600,
            mediaBasePath: typeof res.data.mediaBasePath === 'string' ? res.data.mediaBasePath : '',
          },
          error: null,
        };
      });
  }

  get currentSession(): NvrMediaSessionState | null {
    return this.session;
  }

  isValidAt(timeMs = this.nowMs()): boolean {
    if (!this.session) {
      return false;
    }
    return this.session.issuedAtMs + this.session.ttlSec * 1000 - timeMs > this.refreshLeadMs;
  }

  invalidate(): void {
    this.generation += 1;
    this.session = null;
    this.inFlight = null;
  }

  async ensureSession(
    ctx: WorkbenchRuntimeContext,
    force = false,
  ): Promise<{ ok: boolean; session: NvrMediaSessionState | null; error: string | null }> {
    const key = JSON.stringify([ctx.basePath, ctx.assetBase, ctx.sessionToken, ctx.csrfToken]);
    if (key !== this.contextKey) {
      this.invalidate();
      this.contextKey = key;
    }
    if (!force && this.isValidAt()) {
      return { ok: true, session: this.session, error: null };
    }
    if (force) {
      this.session = null;
    }
    if (!this.inFlight) {
      const generation = this.generation;
      const issuedAtMs = this.nowMs();
      this.inFlight = this.requestSession(ctx)
        .then((result) => {
          if (generation !== this.generation || !result.ok || !result.data || !Number.isFinite(result.data.ttlSec) || issuedAtMs + result.data.ttlSec * 1000 <= this.nowMs()) {
            return null;
          }
          const next: NvrMediaSessionState = {
            ...result.data,
            issuedAtMs,
          };
          this.session = next;
          return next;
        })
        .catch(() => null)
        .finally(() => {
          if (generation === this.generation) this.inFlight = null;
        });
    }
    const granted = await this.inFlight;
    if (!granted) {
      return {
        ok: false,
        session: null,
        error: '媒体访问会话申请失败或已失效，请重试',
      };
    }
    return { ok: true, session: granted, error: null };
  }
}
