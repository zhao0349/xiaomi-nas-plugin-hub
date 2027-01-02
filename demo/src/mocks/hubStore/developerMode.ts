import {
  DEVELOPER_MODE_CLI_BASE,
  normalizeDeveloperModePayload,
  type DeveloperModeStatus,
} from '../../../../frontend/src/lib/developerModeState';
import { buildHostPrivilegeChallengeTriplet } from '../../../../frontend/src/lib/pluginWorkbenches';
import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import type { HubStoreState } from './types';

export function createDisabledDeveloperMode(nowMs = Date.now()): DeveloperModeStatus {
  return normalizeDeveloperModePayload({
    state: 'DISABLED',
    updatedAtMs: nowMs,
  })!;
}

export function setDeveloperMode(state: HubStoreState, next: DeveloperModeStatus): void {
  const prevState = state.developerMode.state;
  state.developerMode = next;
  if (prevState !== next.state) {
    for (const listener of state.developerModeListeners) {
      listener(next.state);
    }
  }
}

export function liveDeveloperMode(state: HubStoreState): DeveloperModeStatus {
  if (state.developerMode.state === 'PENDING') {
    const expMs = state.developerMode.pendingExpiresAtMs;
    const nowMs = Date.now();
    if (expMs !== null && nowMs < expMs) {
      return {
        ...state.developerMode,
        pendingRemainingSec: Math.max(1, Math.ceil((expMs - nowMs) / 1000)),
      };
    }
    setDeveloperMode(state, createDisabledDeveloperMode(nowMs));
  }
  return { ...state.developerMode };
}

export function approveDeveloperModeForDemo(state: HubStoreState): DeveloperModeStatus {
  const current = liveDeveloperMode(state);
  if (current.state !== 'PENDING') {
    return current;
  }
  const nowMs = Date.now();
  setDeveloperMode(
    state,
    normalizeDeveloperModePayload({
      state: 'ENABLED',
      enabled: true,
      enabledAtMs: nowMs,
      expiresAtMs: null,
      enabledVia: 'ssh_approve',
      updatedAtMs: nowMs,
    })!,
  );
  return { ...state.developerMode };
}

function developerModeConflictResponse(state: HubStoreState, kind: 'request' | 'revoke'): Response | null {
  const modeState = liveDeveloperMode(state).state;
  if (kind === 'request' && modeState === 'ENABLED') {
    return errorResponse('开发者模式已开启', 409, {
      errorCode: 'DEVELOPER_MODE_ALREADY_ENABLED',
    });
  }
  if (kind === 'request' && modeState === 'PENDING') {
    return errorResponse('已有开发者模式申请等待批准', 409, {
      errorCode: 'DEVELOPER_MODE_ALREADY_PENDING',
    });
  }
  if (kind === 'revoke' && modeState !== 'ENABLED') {
    return errorResponse('开发者模式尚未开启', 409, {
      errorCode: 'DEVELOPER_MODE_NOT_ENABLED',
    });
  }
  return null;
}

export function handleAuthRoutes(state: HubStoreState, req: DemoRequestContext): Response | null {
  const p = req.path;

  if (p === '/api/auth/session' && req.method === 'GET') {
    return jsonResponse({
      ok: true,
      authenticated: state.authenticated,
      userId: state.authenticated ? state.authUserId : null,
    });
  }
  if (p === '/api/auth/login' && req.method === 'POST') {
    const body = req.bodyJson<{ userId?: unknown; password?: unknown }>();
    const userId = typeof body.userId === 'string' ? body.userId.trim() : '';
    const password = typeof body.password === 'string' ? body.password : '';
    if (!userId || !password.trim()) {
      return errorResponse('请输入 NAS 机主账号 ID 和管理密码', 400);
    }
    state.authenticated = true;
    state.authUserId = userId;
    state.authTokenSeq += 1;
    return jsonResponse({
      ok: true,
      userId: state.authUserId,
      sessionToken: `demo-hub-session-${state.authTokenSeq}`,
      csrfToken: `demo-hub-csrf-${state.authTokenSeq}`,
    });
  }
  if (p === '/api/auth/logout' && req.method === 'POST') {
    if (!state.authenticated) {
      return errorResponse('当前局域网管理会话已失效，请重新登录', 401);
    }
    state.authenticated = false;
    return jsonResponse({ ok: true, loggedOut: true });
  }
  if (!state.authenticated) {
    return errorResponse('登录会话已失效，请重新验证管理员身份', 401);
  }
  if (p === '/api/auth/security' && req.method === 'GET') {
    if (state.authConfigCorrupted) {
      return jsonResponse({
        ok: true,
        customPasswordConfigured: false,
        corrupted: true,
        error: '管理密码记录损坏，请重新设置密码',
      });
    }
    return jsonResponse({
      ok: true,
      customPasswordConfigured: true,
    });
  }
  if (p === '/api/auth/password' && req.method === 'POST') {
    const body = req.bodyJson<{ newPassword?: unknown; confirmPassword?: unknown }>();
    const newPassword = typeof body.newPassword === 'string' ? body.newPassword : '';
    const confirmPassword = typeof body.confirmPassword === 'string' ? body.confirmPassword : '';
    if (Array.from(newPassword.trim()).length < 12) {
      return errorResponse('新密码至少需要 12 个字符', 400);
    }
    if (newPassword !== confirmPassword) {
      return errorResponse('两次输入的新密码不一致', 400);
    }
    state.authConfigCorrupted = false;
    state.authTokenSeq += 1;
    return jsonResponse({
      ok: true,
      sessionToken: `demo-hub-session-${state.authTokenSeq}`,
      csrfToken: `demo-hub-csrf-${state.authTokenSeq}`,
    });
  }
  return null;
}

export function handleDeveloperModeRoutes(state: HubStoreState, req: DemoRequestContext): Response | null {
  const p = req.path;

  if (p === '/api/developer-mode' && req.method === 'GET') {
    return jsonResponse({ ok: true, developerMode: liveDeveloperMode(state) });
  }
  if (
    (p === '/api/developer-mode/request/init' || p === '/api/developer-mode/revoke/init') &&
    req.method === 'POST'
  ) {
    const kind = p.includes('/request/') ? ('request' as const) : ('revoke' as const);
    const conflict = developerModeConflictResponse(state, kind);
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
    const conflict = developerModeConflictResponse(state, 'request');
    if (conflict) return conflict;
    const nowMs = Date.now();
    const pendingCode = 'XMHUBDEV9';
    setDeveloperMode(
      state,
      normalizeDeveloperModePayload({
        state: 'PENDING',
        pendingCode,
        pendingExpiresAtMs: nowMs + 600_000,
        pendingRemainingSec: 600,
        updatedAtMs: nowMs,
        sshApproveCommand: `${DEVELOPER_MODE_CLI_BASE} approve --code ${pendingCode}`,
      })!,
    );
    return jsonResponse({ ok: true, developerMode: liveDeveloperMode(state) });
  }
  if (p === '/api/developer-mode/revoke' && req.method === 'POST') {
    const conflict = developerModeConflictResponse(state, 'revoke');
    if (conflict) return conflict;
    setDeveloperMode(state, createDisabledDeveloperMode(Date.now()));
    return jsonResponse({ ok: true, developerMode: liveDeveloperMode(state) });
  }
  if (p === '/api/developer-mode/pending/cancel' && req.method === 'POST') {
    const current = liveDeveloperMode(state);
    if (current.state === 'ENABLED') {
      return errorResponse('开发者模式已开启，请使用关闭确认弹窗', 409, {
        errorCode: 'DEVELOPER_MODE_ENABLED_REQUIRES_REVOKE',
      });
    }
    if (current.state === 'PENDING') {
      setDeveloperMode(state, createDisabledDeveloperMode(Date.now()));
    }
    return jsonResponse({ ok: true, developerMode: liveDeveloperMode(state) });
  }
  if (
    (p === '/api/developer-mode/request/cancel' || p === '/api/developer-mode/revoke/cancel') &&
    req.method === 'POST'
  ) {
    return jsonResponse({ ok: true, developerMode: liveDeveloperMode(state) });
  }
  return null;
}
