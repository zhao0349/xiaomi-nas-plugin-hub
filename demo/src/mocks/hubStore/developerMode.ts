import { buildHostPrivilegeChallengeTriplet } from '../../../../frontend/src/lib/hostPrivilegeChallenge';
import {
  DEVELOPER_MODE_CLI_BASE,
  type DeveloperModeState,
  type DeveloperModeStatus,
} from '../../../../frontend/src/lib/developerModeState';
import { errorResponse, jsonResponse } from '../types';

export function createDisabledDeveloperModeStatus(nowMs = Date.now()): DeveloperModeStatus {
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

export class DemoDeveloperModeStore {
  private status: DeveloperModeStatus = createDisabledDeveloperModeStatus(0);
  private listeners = new Set<(state: DeveloperModeState) => void>();

  reset(nowMs = Date.now()): void {
    this.setStatus(createDisabledDeveloperModeStatus(nowMs));
  }

  private emitState(): void {
    const current = this.status.state;
    for (const listener of this.listeners) {
      listener(current);
    }
  }

  private setStatus(next: DeveloperModeStatus): void {
    const prevState = this.status.state;
    this.status = next;
    if (prevState !== next.state) {
      this.emitState();
    }
  }

  liveStatus(): DeveloperModeStatus {
    if (this.status.state === 'PENDING') {
      const expMs = this.status.pendingExpiresAtMs;
      const nowMs = Date.now();
      if (expMs !== null && nowMs < expMs) {
        return {
          ...this.status,
          pendingRemainingSec: Math.max(1, Math.ceil((expMs - nowMs) / 1000)),
        };
      }
      this.setStatus(createDisabledDeveloperModeStatus(nowMs));
    }
    return { ...this.status };
  }

  getState(): DeveloperModeState {
    return this.liveStatus().state;
  }

  subscribe(listener: (state: DeveloperModeState) => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  approveForDemo(): DeveloperModeStatus {
    const current = this.liveStatus();
    if (current.state !== 'PENDING') {
      return current;
    }
    const nowMs = Date.now();
    this.setStatus({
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
    return { ...this.status };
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

  handleRequest(pathname: string, method: string): Response | null {
    if (pathname === '/api/developer-mode' && method === 'GET') {
      return jsonResponse({ ok: true, developerMode: this.liveStatus() });
    }
    if (
      (pathname === '/api/developer-mode/request/init' || pathname === '/api/developer-mode/revoke/init') &&
      method === 'POST'
    ) {
      const kind = pathname.includes('/request/') ? ('request' as const) : ('revoke' as const);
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
    if (pathname === '/api/developer-mode/request/confirm' && method === 'POST') {
      return jsonResponse({ ok: true, confirmed: true });
    }
    if (pathname === '/api/developer-mode/request' && method === 'POST') {
      const conflict = this.conflictResponse('request');
      if (conflict) return conflict;
      const nowMs = Date.now();
      const pendingCode = 'XMHUBDEV9';
      this.setStatus({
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
    if (pathname === '/api/developer-mode/revoke' && method === 'POST') {
      const conflict = this.conflictResponse('revoke');
      if (conflict) return conflict;
      this.setStatus(createDisabledDeveloperModeStatus(Date.now()));
      return jsonResponse({ ok: true, developerMode: this.liveStatus() });
    }
    if (pathname === '/api/developer-mode/pending/cancel' && method === 'POST') {
      const current = this.liveStatus();
      if (current.state === 'ENABLED') {
        return errorResponse('开发者模式已开启，请使用关闭确认弹窗', 409, {
          errorCode: 'DEVELOPER_MODE_ENABLED_REQUIRES_REVOKE',
        });
      }
      if (current.state === 'PENDING') {
        this.setStatus(createDisabledDeveloperModeStatus(Date.now()));
      }
      return jsonResponse({ ok: true, developerMode: this.liveStatus() });
    }
    if (
      (pathname === '/api/developer-mode/request/cancel' || pathname === '/api/developer-mode/revoke/cancel') &&
      method === 'POST'
    ) {
      return jsonResponse({ ok: true, developerMode: this.liveStatus() });
    }
    return null;
  }
}
