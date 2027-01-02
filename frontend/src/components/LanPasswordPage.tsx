import type { FormEvent } from 'react';
import { HyperGlassPasswordInput } from './HyperGlassPasswordInput';

export type LanPasswordView = 'login' | 'reset' | 'setup';

interface LanPasswordPageProps {
  view: LanPasswordView;
  busy: boolean;
  error: string | null;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
  onCancel: () => void;
}

export function LanPasswordPage({ view, busy, error, onSubmit, onCancel }: LanPasswordPageProps) {
  const login = view === 'login';
  const title = login ? '局域网登录' : '重置密码';

  return (
    <section className="hg-lan-auth-card" aria-labelledby="lan-password-title">
      <h2 id="lan-password-title" className="hg-modal-title">{title}</h2>
      {view === 'setup' && (
        <p className="hg-plugin-summary">请先设置局域网登录密码，保存后即可进入插件中心。</p>
      )}
      <form onSubmit={onSubmit} style={{ display: 'grid', gap: 12, marginTop: 16 }}>
        {login ? (
          <>
            <div>
              <label htmlFor="lan-user-id" className="hg-field-label">机主账号 ID</label>
              <input id="lan-user-id" name="userId" type="text" required defaultValue="u10001"
                className="hg-text-input" autoComplete="username" placeholder="例如 u10001" />
            </div>
            <div>
              <label htmlFor="lan-password" className="hg-field-label">管理密码</label>
              <HyperGlassPasswordInput id="lan-password" name="password" required
                className="hg-text-input" autoComplete="current-password" />
            </div>
          </>
        ) : (
          <>
            <div>
              <label htmlFor="new-lan-password" className="hg-field-label">新密码（至少 12 个字符）</label>
              <HyperGlassPasswordInput id="new-lan-password" name="newPassword" required minLength={12}
                className="hg-text-input" autoComplete="new-password" autoFocus />
            </div>
            <div>
              <label htmlFor="confirm-lan-password" className="hg-field-label">确认新密码</label>
              <HyperGlassPasswordInput id="confirm-lan-password" name="confirmPassword" required
                className="hg-text-input" autoComplete="new-password" />
            </div>
          </>
        )}
        {error && <p className="hg-modal-danger-box" role="alert">{error}</p>}
        <button type="submit" id={login ? undefined : 'saveLanPasswordBtn'}
          className="hg-btn hg-btn-primary hg-btn-full" disabled={busy}>
          {login ? (busy ? '正在登录…' : '登录') : (busy ? '正在保存…' : '保存新密码')}
        </button>
        {view === 'reset' && (
          <button type="button" id="cancelLanPasswordBtn" className="hg-btn hg-btn-glass hg-btn-full" onClick={onCancel} disabled={busy}>
            取消
          </button>
        )}
      </form>
    </section>
  );
}
