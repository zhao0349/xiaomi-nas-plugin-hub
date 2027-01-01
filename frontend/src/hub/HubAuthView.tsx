import React, { useState } from 'react';
import { LanPasswordPage, type LanPasswordView } from '../components/LanPasswordPage';
import type { ToastOptions } from '../components/NotificationCenterProvider';
import { buildLanLoginPayload } from '../lib/navigation';

export interface HubAuthViewProps {
  view: LanPasswordView;
  authError: string | null;
  setAuthError: React.Dispatch<React.SetStateAction<string | null>>;
  setView: React.Dispatch<React.SetStateAction<'checking' | 'market' | LanPasswordView>>;
  hubUrl: (relPath: string) => string;
  buildAuthedHeaders: (includeJson?: boolean, includeCsrf?: boolean) => Record<string, string>;
  acceptAndRefresh: (newSession: string, newCsrf: string) => void;
  clearAuthSession: (message?: string) => void;
  showToast: (message: string, options?: ToastOptions) => void;
  fetchAuthSecurity: (opts?: { overrideSessionToken?: string; manual?: boolean }) => Promise<void>;
  fetchCatalog: (mode?: 'load' | 'refresh' | 'background', overrideSessionToken?: string) => Promise<void>;
}

export const HubAuthView: React.FC<HubAuthViewProps> = ({
  view,
  authError,
  setAuthError,
  setView,
  hubUrl,
  buildAuthedHeaders,
  acceptAndRefresh,
  clearAuthSession,
  showToast,
  fetchAuthSecurity,
  fetchCatalog,
}) => {
  const [authBusy, setAuthBusy] = useState(false);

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

  return (
    <LanPasswordPage
      key={view}
      view={view}
      busy={authBusy}
      error={authError}
      onSubmit={view === 'login' ? handleLanLogin : handlePasswordReset}
      onCancel={() => {
        setAuthError(null);
        setView('market');
      }}
    />
  );
};
