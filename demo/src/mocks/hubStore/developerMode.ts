import { buildHostPrivilegeChallengeTriplet } from '../../../../frontend/src/lib/pluginWorkbenches';
import {
  DEVELOPER_MODE_CLI_BASE,
  type DeveloperModeState,
  type DeveloperModeStatus,
} from '../../../../frontend/src/lib/developerModeState';
import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';

export class DemoDeveloperModeStore {
  private developerMode: DeveloperModeStatus = this.createDisabledDeveloperMode(0);
  private developerModeListeners = new Set<(state: DeveloperModeState) => void>();

  reset(nowMs = Date.now()): void {
    this.setDeveloperMode(this.createDisabledDeveloperMode(nowMs));
  }

  private createDisabledDeveloperMode(nowMs = Date.now()): DeveloperModeStatus {
    return {
      state: 'DISABLED',
      enabled: false,
      pendingCode: '',
      pendingExpiresAtMs: null,
      pendingRemainingSec: 0,
      enabledAtMs: null,
      expiresAtMs: null,
      enabledVia: null,
      updatedAtMs: nowMs,
      sshApproveCommand: `${DEVELOPER_MODE_CLI_BASE} approve --code <CODE>`,
      sshRequestCommand: `${DEVELOPER_MODE_CLI_BASE} request`,
      sshRevokeCommand: `${DEVELOPER_MODE_CLI_BASE} revoke`,
    };
  }

  private emitDeveloperModeState(): void {
    const current = this.developerMode.state;
    for (const listener of this.developerModeListeners) {
      listener(current);
    }
  }

  private setDeveloperMode(next: DeveloperModeStatus): void {
    const prevState = this.developerMode.state;
    this.developerMode = next;
    if (prevState !== next.state) {
      this.emitDeveloperModeState();
    }
  }

  liveStatus(): DeveloperModeStatus {
    if (this.developerMode.state === 'PENDING') {
      const expMs = this.developerMode.pendingExpiresAtMs;
      const nowMs = Date.now();
      if (expMs !== null && nowMs < expMs) {
        return {
          ...this.developerMode,
          pendingRemainingSec: Math.max(1, Math.ceil((expMs - nowMs) / 1000)),
        };
      }
      this.setDeveloperMode(this.createDisabledDeveloperMode(nowMs));
    }
    return { ...this.developerMode };
  }

  getState(): DeveloperModeState {
    return this.liveStatus().state;
  }

  subscribe(listener: (state: DeveloperModeState) => void): () => void {
    this.developerModeListeners.add(listener);
    return () => {
      this.developerModeListeners.delete(listener);
    };
  }

  approveForDemo(): DeveloperModeStatus {
    const current = this.liveStatus();
    if (current.state !== 'PENDING') {
      return current;
    }
    const nowMs = Date.now();
    this.setDeveloperMode({
      state: 'ENABLED',
      enabled: true,
      pendingCode: '',
      pendingExpiresAtMs: null,
      pendingRemainingSec: 0,
      enabledAtMs: nowMs,
      expiresAtMs: null,
      enabledVia: 'ssh_approve',
      updatedAtMs: nowMs,
      sshApproveCommand: `${DEVELOPER_MODE_CLI_BASE} approve --code <CODE>`,
      sshRequestCommand: `${DEVELOPER_MODE_CLI_BASE} request`,
      sshRevokeCommand: `${DEVELOPER_MODE_CLI_BASE} revoke`,
    });
    return { ...this.developerMode };
  }

  private conflictResponse(kind: 'request' | 'revoke'): Response | null {
    const state = this.liveStatus().state;
    if (kind === 'request' && state === 'ENABLED') {
      return errorResponse('开发者模式已开启', 409, {
        errorCode: 'DEVELOPER_MODE_ALREADY_ENABLED',
      });
    }
    if (kind === 'request' && state === 'PENDING') {
      return errorResponse('已有开发者模式申请等待批准', 409, {
        errorCode: 'DEVELOPER_MODE_ALREADY_PENDING',
      });
    }
    if (kind === 'revoke' && state !== 'ENABLED') {
      return errorResponse('开发者模式尚未开启', 409, {
        errorCode: 'DEVELOPER_MODE_NOT_ENABLED',
      });
    }
    return null;
  }

  handle(req: DemoRequestContext): Response | null {
    const p = req.path;
    if (p === '/api/developer-mode' && req.method === 'GET') {
      return jsonResponse({ ok: true, developerMode: this.liveStatus() });
    }
    if (
      (p === '/api/developer-mode/request/init' || p === '/api/developer-mode/revoke/init') &&
      req.method === 'POST'
    ) {
      const kind = p.includes('/request/') ? ('request' as const) : ('revoke' as const);
      const conflict = this.conflictResponse(kind);
      if (conflict) return conflict;
      const triplet = buildHostPrivilegeChallengeTriplet({
        challengeId: `dev-${Date.now()}`,
        kind,
        nonce: `dev-nonce-${Date.now()}`,
        issuedAtMs: Date.now(),
        expiresAtMs: Date.now() + 300_000,
        ttlSec: 300,
        minDelaySec: kind === 'request' ? 3 : 1,
      });
      return jsonResponse({
        ok: true,
        challenge: {
          ...triplet,
          kind,
          expiresAtMs: Date.now() + 300_000,
          ttlSec: 300,
          minDelaySec: kind === 'request' ? 3 : 1,
        },
      });
    }
    if (p === '/api/developer-mode/request/confirm' && req.method === 'POST') {
      return jsonResponse({ ok: true, confirmed: true });
    }
    if (p === '/api/developer-mode/request' && req.method === 'POST') {
      const conflict = this.conflictResponse('request');
      if (conflict) return conflict;
      const nowMs = Date.now();
      const pendingCode = 'XMHUBDEV9';
      this.setDeveloperMode({
        state: 'PENDING',
        enabled: false,
        pendingCode,
        pendingExpiresAtMs: nowMs + 600_000,
        pendingRemainingSec: 600,
        enabledAtMs: null,
        expiresAtMs: null,
        enabledVia: null,
        updatedAtMs: nowMs,
        sshApproveCommand: `${DEVELOPER_MODE_CLI_BASE} approve --code ${pendingCode}`,
        sshRequestCommand: `${DEVELOPER_MODE_CLI_BASE} request`,
        sshRevokeCommand: `${DEVELOPER_MODE_CLI_BASE} revoke`,
      });
      return jsonResponse({ ok: true, developerMode: this.liveStatus() });
    }
    if (p === '/api/developer-mode/revoke' && req.method === 'POST') {
      const conflict = this.conflictResponse('revoke');
      if (conflict) return conflict;
      this.setDeveloperMode(this.createDisabledDeveloperMode(Date.now()));
      return jsonResponse({ ok: true, developerMode: this.liveStatus() });
    }
    if (p === '/api/developer-mode/pending/cancel' && req.method === 'POST') {
      const current = this.liveStatus();
      if (current.state === 'ENABLED') {
        return errorResponse('开发者模式已开启，请使用关闭确认弹窗', 409, {
          errorCode: 'DEVELOPER_MODE_ENABLED_REQUIRES_REVOKE',
        });
      }
      if (current.state === 'PENDING') {
        this.setDeveloperMode(this.createDisabledDeveloperMode(Date.now()));
      }
      return jsonResponse({ ok: true, developerMode: this.liveStatus() });
    }
    if (
      (p === '/api/developer-mode/request/cancel' || p === '/api/developer-mode/revoke/cancel') &&
      req.method === 'POST'
    ) {
      return jsonResponse({ ok: true, developerMode: this.liveStatus() });
    }
    return null;
  }
}
