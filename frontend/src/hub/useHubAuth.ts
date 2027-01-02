import type React from 'react';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { LanPasswordView } from '../components/LanPasswordPage';
import {
  normalizeHubAuthSecurityStatus,
  type HubAuthSecurityStatus,
} from '../lib/authSecurityState';
import { buildLanLoginPayload, resolveLanLogoutOutcome } from '../lib/navigation';
import type { ToastOptions } from '../lib/toastController';

export interface UseHubAuthParams {
  view: 'checking' | 'market' | LanPasswordView;
  setAuthError: React.Dispatch<React.SetStateAction<string | null>>;
  setErrorMessage: React.Dispatch<React.SetStateAction<string | null>>;
  sessionTokenRef: React.RefObject<string>;
  csrfTokenRef: React.RefObject<string>;
  hubUrl: (relPath: string) => string;
  buildAuthedHeaders: (includeJson?: boolean, includeCsrf?: boolean) => Record<string, string>;
  acceptSession: (newSession: string, newCsrf: string) => void;
  clearAuthSession: (message?: string) => void;
  refreshNotifications: () => Promise<void>;
  fetchCatalog: (
    mode?: 'load' | 'refresh' | 'background' | 'silent',
    overrideSessionToken?: string,
  ) => Promise<void>;
  showToast: (message: string, options?: ToastOptions) => void;
}

export function useHubAuth({
  view,
  setAuthError,
  setErrorMessage,
  sessionTokenRef,
  csrfTokenRef,
  hubUrl,
  buildAuthedHeaders,
  acceptSession,
  clearAuthSession,
  refreshNotifications,
  fetchCatalog,
  showToast,
}: UseHubAuthParams) {
  const [authBusy, setAuthBusy] = useState(false);
  const [authSecurity, setAuthSecurity] = useState<HubAuthSecurityStatus | null>(null);
  const [authSecurityChecking, setAuthSecurityChecking] = useState<boolean>(false);
  const authSecuritySeqRef = useRef<number>(0);
  const authSecurityAbortRef = useRef<AbortController | null>(null);

  const acceptAndRefresh = useCallback(
    (newSession: string, newCsrf: string) => {
      acceptSession(newSession, newCsrf);
      void refreshNotifications();
    },
    [acceptSession, refreshNotifications],
  );

  const resetAuthSecurity = useCallback(() => {
    authSecuritySeqRef.current += 1;
    authSecurityAbortRef.current?.abort();
    authSecurityAbortRef.current = null;
    setAuthSecurity(null);
    setAuthSecurityChecking(false);
  }, []);

  const fetchAuthSecurity = useCallback(
    async (opts?: { overrideSessionToken?: string; manual?: boolean }) => {
      const manual = opts?.manual === true;
      const reqSeq = ++authSecuritySeqRef.current;
      authSecurityAbortRef.current?.abort();
      const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
      authSecurityAbortRef.current = controller;
      setAuthSecurityChecking(true);
      try {
        const headers: Record<string, string> = {};
        const activeSession =
          opts?.overrideSessionToken !== undefined
            ? opts.overrideSessionToken
            : sessionTokenRef.current;
        if (activeSession) {
          headers['X-Hub-Session'] = activeSession;
        }
        const resp = await fetch(hubUrl('api/auth/security'), {
          method: 'GET',
          credentials: 'same-origin',
          cache: 'no-store',
          headers,
          signal: controller?.signal,
        });
        if (reqSeq !== authSecuritySeqRef.current) {
          return;
        }
        if (resp.status === 401) {
          clearAuthSession();
          return;
        }
        if (!resp.ok) {
          if (manual) {
            const errBody = (await resp.json().catch(() => null)) as { error?: unknown } | null;
            if (reqSeq !== authSecuritySeqRef.current) {
              return;
            }
            const serverErr =
              errBody && typeof errBody.error === 'string' && errBody.error.trim()
                ? errBody.error.trim()
                : '';
            showToast(serverErr || `密码状态检测失败 (${resp.status})`, { tone: 'error' });
          }
          return;
        }
        const body = (await resp.json().catch(() => null)) as unknown;
        if (reqSeq !== authSecuritySeqRef.current) {
          return;
        }
        const normalized = normalizeHubAuthSecurityStatus(body);
        if (normalized) {
          if (
            typeof body === 'object' &&
            body !== null &&
            !Array.isArray(body)
          ) {
            const rawSession = (body as { sessionToken?: unknown }).sessionToken;
            const rawCsrf = (body as { csrfToken?: unknown }).csrfToken;
            if (
              typeof rawSession === 'string' &&
              rawSession.trim() &&
              typeof rawCsrf === 'string' &&
              rawCsrf.trim()
            ) {
              acceptAndRefresh(rawSession, rawCsrf);
            }
          }
          setAuthSecurity(normalized);
          if (manual) {
            showToast(
              normalized.corrupted
                ? normalized.error || '管理密码记录仍处于异常状态'
                : '局域网管理密码配置已恢复正常',
              { tone: normalized.corrupted ? 'error' : 'success' },
            );
          }
        } else if (manual) {
          showToast('密码状态检测返回异常，请稍后重试', { tone: 'error' });
        }
      } catch {
        if (controller?.signal.aborted || reqSeq !== authSecuritySeqRef.current) {
          return;
        }
        if (manual) {
          showToast('密码状态检测失败，请检查网络连接后重试', { tone: 'error' });
        }
      } finally {
        if (authSecurityAbortRef.current === controller) {
          authSecurityAbortRef.current = null;
        }
        if (reqSeq === authSecuritySeqRef.current) {
          setAuthSecurityChecking(false);
        }
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen auth/session callback deps; defer semantic review to dedicated follow-up.
    [acceptAndRefresh, clearAuthSession, hubUrl, showToast],
  );

  useEffect(() => () => {
    authSecuritySeqRef.current += 1;
    authSecurityAbortRef.current?.abort();
    authSecurityAbortRef.current = null;
  }, []);

  const handlePasswordReset = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const newPassword = String(fields.get('newPassword'));
    const confirmPassword = String(fields.get('confirmPassword'));
    if (Array.from(newPassword.trim()).length < 12) {
      setAuthError('新密码至少需要 12 个字符');
      return;
    }
    if (newPassword !== confirmPassword) {
      setAuthError('两次输入的新密码不一致');
      return;
    }
    setAuthBusy(true);
    setAuthError(null);
    try {
      const resp = await fetch(hubUrl('api/auth/password'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: buildAuthedHeaders(true, true),
        body: JSON.stringify({ newPassword, confirmPassword }),
      });
      const body = await resp.json();
      if (
        (view === 'setup' && resp.status === 401) ||
        (resp.status === 403 && body?.errorCode === 'PASSWORD_RESET_REQUIRED')
      ) {
        window.location.reload();
        return;
      }
      if (resp.status === 401) {
        clearAuthSession('会话已失效，请重新登录');
        return;
      }
      if (!resp.ok || !body?.ok || !body.sessionToken || !body.csrfToken) {
        throw new Error(body?.error || '重置密码失败');
      }
      acceptAndRefresh(body.sessionToken, body.csrfToken);
      showToast('新密码已保存', { tone: 'success' });
      void fetchAuthSecurity({ overrideSessionToken: body.sessionToken });
      await fetchCatalog('refresh', body.sessionToken);
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : '重置密码失败');
    } finally {
      setAuthBusy(false);
    }
  };

  const handleLanLogin = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const loginPayload = buildLanLoginPayload(String(fields.get('userId')), String(fields.get('password')));
    if (!loginPayload) {
      setAuthError('请输入 NAS 机主账号 ID 和管理密码');
      return;
    }

    setAuthBusy(true);
    setAuthError(null);
    try {
      const resp = await fetch(hubUrl('api/auth/login'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(loginPayload),
      });
      const body = (await resp.json().catch(() => null)) as {
        ok?: boolean;
        sessionToken?: string;
        csrfToken?: string;
        errorCode?: string;
        rateLimitScope?: string;
        error?: string;
      } | null;

      if (resp.status === 403 && body?.errorCode === 'PASSWORD_RESET_REQUIRED') {
        window.location.reload();
        return;
      }
      if (!resp.ok || !body?.ok || !body.sessionToken || !body.csrfToken) {
        let errMsg = body?.error || '登录失败，请核对机主账号 ID 和管理密码';
        if (
          body?.errorCode === 'LOGIN_RATE_LIMITED' &&
          body?.rateLimitScope === 'global' &&
          !errMsg.includes('小米')
        ) {
          errMsg += '（也可直接从小米智能存储 App 进入插件中心）';
        }
        throw new Error(errMsg);
      }

      acceptAndRefresh(body.sessionToken, body.csrfToken);
      showToast('已通过局域网管理认证', { tone: 'success' });
      await fetchCatalog('load', body.sessionToken);
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : '认证请求失败');
    } finally {
      setAuthBusy(false);
    }
  };

  const handleLanLogout = useCallback(async () => {
    const activeSession = sessionTokenRef.current;
    const activeCsrf = csrfTokenRef.current;
    try {
      const headers: Record<string, string> = {};
      if (activeSession) {
        headers['X-Hub-Session'] = activeSession;
      }
      if (activeCsrf) {
        headers['X-CSRF-Token'] = activeCsrf;
      }
      const res = await fetch(hubUrl('api/auth/logout'), {
        method: 'POST',
        credentials: 'same-origin',
        headers,
      });
      let payloadOk: boolean | null = null;
      let serverError: string | null = null;
      try {
        const data = (await res.json()) as { ok?: unknown; error?: unknown };
        payloadOk = typeof data?.ok === 'boolean' ? data.ok : null;
        serverError = typeof data?.error === 'string' ? data.error : null;
      } catch {
        payloadOk = null;
      }
      const outcome = resolveLanLogoutOutcome({
        httpStatus: res.status,
        payloadOk,
        serverError,
      });
      if (outcome.clearLocalSession) {
        clearAuthSession();
      } else {
        setErrorMessage(outcome.message);
      }
      showToast(outcome.message);
    } catch {
      const outcome = resolveLanLogoutOutcome({ networkError: true });
      setErrorMessage(outcome.message);
      showToast(outcome.message);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen auth/session callback deps; defer semantic review to dedicated follow-up.
  }, [clearAuthSession, hubUrl, showToast]);

  return {
    authBusy,
    authSecurity,
    authSecurityChecking,
    fetchAuthSecurity,
    resetAuthSecurity,
    handlePasswordReset,
    handleLanLogin,
    handleLanLogout,
  };
}
