import { ProgressBar } from '../../../frontend/src/components/ProgressBar';
import {
  formatBytes,
  formatTimestamp,
  realtimeStatusMeta,
  type MiCloudAccountSummary,
} from './types';
import type { MiCloudBackupWorkbenchController } from './useMiCloudBackupWorkbench';

interface AccountsTabPanelProps {
  ctrl: MiCloudBackupWorkbenchController;
  onDeleteAccount: (acct: MiCloudAccountSummary) => void;
}

export function AccountsTabPanel({ ctrl, onDeleteAccount }: AccountsTabPanelProps) {
  const {
    accounts,
    busyAccountIds,
    setReloginAccount,
    setLoginModalOpen,
    setE2eeAccount,
    handleRefreshAccount,
  } = ctrl;

  return (
            <>
          {accounts.length === 0 ? (
            <div className="mcb-card mcb-empty">
              <h2>尚未连接小米账号</h2>
              <p>点击右上角「添加小米账号」，支持多账号同时常驻并独立管理全部 7 类云端数据备份与端到端加密密钥。</p>
            </div>
          ) : (
            <div className="mcb-grid">
              {accounts.map((acct) => {
                const used = acct.quotaUsedBytes ?? 0;
                const total = acct.quotaTotalBytes ?? 0;
                const pct = total > 0 ? Math.min(100, (used / total) * 100) : 0;
                const needUnlock = acct.e2eeStatus === 'open' && !acct.e2eeUnlocked;
                const rtMeta = realtimeStatusMeta(acct.realtimeStatus);
                const isAccountBusy = Boolean(busyAccountIds[acct.accountId]);
                return (
                  <article key={acct.accountId} className="mcb-card" data-testid={`mcb-account-card-${acct.accountId}`}>
                    <div className="mcb-card-header">
                      <div className="mcb-card-title-wrap">
                        <div className="mcb-card-title-row">
                          <h2 className="mcb-card-title">{acct.nickname}</h2>
                          <div className="mcb-badges">
                            <span
                              className={`mcb-badge ${
                                acct.status === 'ok'
                                  ? 'mcb-badge-success'
                                  : acct.status === 'auth_expired'
                                    ? 'mcb-badge-danger'
                                    : 'mcb-badge-warning'
                              }`}
                            >
                              {acct.status === 'ok' ? '已连接' : acct.status === 'auth_expired' ? '需重新登录' : '状态异常'}
                            </span>
                            <span
                              className={`mcb-badge ${
                                acct.e2eeStatus !== 'open'
                                  ? 'mcb-badge-neutral'
                                  : acct.e2eeUnlocked
                                    ? 'mcb-badge-success'
                                    : 'mcb-badge-warning'
                              }`}
                            >
                              {acct.e2eeStatus !== 'open'
                                ? '未开启 E2EE'
                                : acct.e2eeUnlocked
                                  ? 'E2EE 已解锁'
                                  : '需 6 位验证码解锁'}
                            </span>
                            {rtMeta ? <span className={`mcb-badge mcb-badge-${rtMeta.tone}`}>{rtMeta.label}</span> : null}
                          </div>
                        </div>
                        <span className="mcb-card-sub">ID：{acct.maskedUserId}</span>
                      </div>
                      <div className="mcb-card-actions">
                        {needUnlock ? (
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm hg-btn-primary"
                            onClick={() => setE2eeAccount(acct)}
                            data-testid={`mcb-unlock-e2ee-${acct.accountId}`}
                          >
                            解锁 E2EE
                          </button>
                        ) : null}
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={isAccountBusy}
                          aria-busy={isAccountBusy || undefined}
                          data-testid={`mcb-refresh-account-${acct.accountId}`}
                          onClick={() => void handleRefreshAccount(acct)}
                        >
                          {isAccountBusy ? '刷新中…' : '刷新状态'}
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => {
                            setReloginAccount(acct);
                            setLoginModalOpen(true);
                          }}
                        >
                          重新登录
                        </button>
                        <button
                          type="button"
                          id={`mcb-delete-account-${acct.accountId}`}
                          className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                          data-testid={`mcb-delete-account-${acct.accountId}`}
                          onClick={() => onDeleteAccount(acct)}
                        >
                          移除账号
                        </button>
                      </div>
                    </div>

                    <div className="mcb-account-body">
                      {total > 0 ? (
                        <ProgressBar
                          ariaLabel={`${acct.nickname} 云空间配额`}
                          spec={{ kind: 'capacity', percent: pct, resourceKind: 'storage' }}
                        />
                      ) : null}
                      <div className="mcb-card-footer-meta">
                        {total > 0 ? (
                          <span className="mcb-card-sub hg-tabular-nums">
                            云空间：{formatBytes(used)} / {formatBytes(total)}
                            {acct.quotaLevel ? ` · ${acct.quotaLevel}` : ''}
                          </span>
                        ) : null}
                        <span className="mcb-card-sub hg-tabular-nums">最近检查：{formatTimestamp(acct.lastCheckAt)}</span>
                        {acct.realtimeLastEventAt ? (
                          <span className="mcb-card-sub hg-tabular-nums">
                            最近推送：{formatTimestamp(acct.realtimeLastEventAt)}
                          </span>
                        ) : null}
                      </div>
                      {acct.lastError ? <p className="mcb-field-error">{acct.lastError}</p> : null}
                    </div>
                  </article>
                );
              })}
            </div>
          )}
            </>
  );
}
