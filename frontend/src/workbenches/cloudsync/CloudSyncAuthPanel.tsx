import React from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import {
  CLOUD_SYNC_PROVIDERS,
  type CloudSyncProviderId,
  type CloudSyncState,
  getCloudExceptionPresentation,
} from '../../lib/pluginWorkbenches';
import { buildQrSvgPath } from '../../lib/qrSvg';

export interface CloudSyncAuthPanelProps {
  providerId: CloudSyncProviderId;
  state: CloudSyncState;
  guideExpanded: boolean;
  hadPreviousConnection: boolean;
  qrUrl: string;
  liveQrMatrix: boolean[][] | null;
  cleanupIncomplete: boolean;
  liveLoaded: boolean;
  poolReady: boolean;
  loadingStatus: boolean;
  mutationBusy: boolean;
  onRefreshStatus: () => void;
  onToggleGuide: () => void;
  onAppIdInputChange: (nextValue: string) => void;
  onVerifyAndContinue: () => void;
  onCancelChangeAppId: () => void;
  onOpenChangeAppId: () => void;
  onRefreshQrExpired: () => void;
  onPollQrSession: () => void;
  onRefreshQrLive: () => void;
  onOpenLogoutModal: () => void;
  onOpenCreateTaskModal: () => void;
  onExceptionPrimaryAction: (action: 'change_app_id' | 'rescan_qr' | 'retry_connect') => void;
}

export const CloudSyncAuthPanel: React.FC<CloudSyncAuthPanelProps> = ({
  providerId,
  state,
  guideExpanded,
  hadPreviousConnection,
  qrUrl,
  liveQrMatrix,
  cleanupIncomplete,
  liveLoaded,
  poolReady,
  loadingStatus,
  mutationBusy,
  onRefreshStatus,
  onToggleGuide,
  onAppIdInputChange,
  onVerifyAndContinue,
  onCancelChangeAppId,
  onOpenChangeAppId,
  onRefreshQrExpired,
  onPollQrSession,
  onRefreshQrLive,
  onOpenLogoutModal,
  onOpenCreateTaskModal,
  onExceptionPrimaryAction,
}) => {
  const providerMeta = CLOUD_SYNC_PROVIDERS[providerId];

  return (
    <section className="hg-dm-panel" data-testid="cloudsync-top-card">
      {/* Phase 1: Unconfigured or Changing App ID */}
      {state.phase === 'unconfigured' || state.phase === 'changing_app_id' ? (
        <div data-testid="cloudsync-appid-Config-view">
          <div className="hg-dm-panel-head">
            <div className="hg-dm-panel-title-wrap">
              <span className="hg-dm-section-icon">
                <HyperGlassIcon name="plugin-backup" size={18} />
              </span>
              <div>
                <h2 className="hg-dm-panel-title">{providerMeta.workbenchTitle}</h2>
              </div>
            </div>

            <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={loadingStatus || mutationBusy}
                onClick={onRefreshStatus}
                data-testid="cloudsync-refresh-btn"
              >
                {loadingStatus ? '刷新中…' : '刷新状态'}
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                onClick={onToggleGuide}
                data-testid="cloudsync-toggle-guide-btn"
              >
                查看申请说明
              </button>
            </div>
          </div>

          {hadPreviousConnection ? (
            <div
              className="hg-modal-info-box"
              style={{ marginBottom: 12 }}
              data-testid="cloudsync-change-appid-pre-notice"
            >
              更换成功后需重新扫码，已同步文件保留。
            </div>
          ) : null}

          {guideExpanded ? (
            <div
              className="hg-modal-info-box"
              style={{ marginBottom: 12 }}
              data-testid="cloudsync-appid-guide-box"
            >
              <strong style={{ display: 'block', marginBottom: 6, color: 'var(--text-primary)' }}>
                {providerMeta.guideTitle}
              </strong>
              <div className="hg-completed-path-list">
                {providerMeta.guideSteps.map((step) => (
                  <span key={step}>{step}</span>
                ))}
              </div>
            </div>
          ) : null}

          <div className="hg-workbench-stack" style={{ gap: 12 }}>
            <div>
              <label className="hg-field-label" htmlFor={`appid-input-${providerId}`}>
                App ID（当前已保存：<span className="hg-tabular-nums">{state.savedAppId || '未配置'}</span>）
              </label>
              <input
                id={`appid-input-${providerId}`}
                type="text"
                className="hg-input hg-tabular-nums"
                placeholder={providerMeta.appIdPlaceholder}
                value={state.appIdInput}
                onChange={(e) => onAppIdInputChange(e.target.value)}
                data-testid="cloudsync-appid-input"
              />
            </div>

            {state.appIdVerifyError ? (
              <div
                className="hg-modal-danger-box"
                role="alert"
                data-testid="cloudsync-appid-verify-error"
              >
                {state.appIdVerifyError}
              </div>
            ) : null}

            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, justifyContent: 'space-between' }}>
              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-primary"
                  disabled={state.isVerifyingAppId || mutationBusy}
                  onClick={onVerifyAndContinue}
                  data-testid="cloudsync-verify-continue-btn"
                >
                  {state.isVerifyingAppId ? '正在验证…' : '验证并继续'}
                </button>
                {state.activeAccount ? (
                  <button
                    type="button"
                    className="hg-btn"
                    onClick={onCancelChangeAppId}
                    data-testid="cloudsync-cancel-change-appid-btn"
                  >
                    返回已连接状态
                  </button>
                ) : null}
              </div>
            </div>
          </div>
        </div>
      ) : null}

      {/* Phase 2: QR Connecting */}
      {state.phase === 'qr_connecting' ? (
        <div data-testid="cloudsync-qr-connecting-view">
          <div className="hg-dm-panel-head">
            <div className="hg-dm-panel-title-wrap">
              <span className="hg-dm-section-icon">
                <HyperGlassIcon name="qr-code" size={18} />
              </span>
              <div>
                <h2 className="hg-dm-panel-title" data-testid="cloudsync-connect-heading">
                  {providerMeta.connectHeading}
                </h2>
                <div
                  className="hg-status-chip hg-tabular-nums"
                  style={{ marginTop: 4, fontSize: 12.5, color: 'var(--text-secondary)', overflowWrap: 'anywhere', maxWidth: '100%' }}
                >
                  当前 App ID：{state.savedAppId}
                </div>
              </div>
            </div>

            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <span className="hg-dm-status-pill hg-pill-system" data-testid="cloudsync-qr-status-pill">
                等待授权
              </span>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                onClick={onOpenChangeAppId}
                data-testid="cloudsync-qr-change-appid-btn"
              >
                更换 App ID
              </button>
            </div>
          </div>

          <div
            style={{
              display: 'flex',
              flexDirection: 'column',
              alignItems: 'center',
              gap: 12,
              padding: '12px 0',
              minWidth: 0,
              maxWidth: '100%',
            }}
          >
            {/* Pure-white #FFFFFF quiet-zone QR box */}
            <div className="hg-qr-quiet-box" data-testid="cloudsync-qr-quiet-box">
              {qrUrl.startsWith('data:image/') ? (
                <img
                  src={qrUrl}
                  width={136}
                  height={136}
                  alt={`${providerMeta.providerName}授权二维码`}
                />
              ) : liveQrMatrix ? (
                <svg
                  role="img"
                  width="136"
                  height="136"
                  viewBox={`-4 -4 ${liveQrMatrix.length + 8} ${liveQrMatrix.length + 8}`}
                  fill="none"
                  aria-label={`${providerMeta.providerName}授权二维码`}
                >
                  <rect
                    x={-4}
                    y={-4}
                    width={liveQrMatrix.length + 8}
                    height={liveQrMatrix.length + 8}
                    fill="#FFFFFF"
                  />
                  <path
                    d={buildQrSvgPath(liveQrMatrix)}
                    fill="#111622"
                    shapeRendering="crispEdges"
                  />
                </svg>
              ) : (
                <span>{qrUrl ? '授权链接过长，无法显示二维码' : '等待授权二维码'}</span>
              )}
              {state.qrExpired ? (
                <button
                  type="button"
                  className="hg-btn hg-btn-primary hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={onRefreshQrExpired}
                  data-testid="cloudsync-qr-refresh-btn"
                >
                  二维码已过期 · 重新获取
                </button>
              ) : null}
            </div>

            <p
              style={{ fontSize: 13, color: 'var(--text-secondary)', textAlign: 'center', margin: 0 }}
              data-testid="cloudsync-qr-mobile-hint"
            >
              {liveQrMatrix || qrUrl.startsWith('data:image/')
                ? `请使用${providerMeta.providerName}手机客户端扫描上方二维码完成授权`
                : '可重新获取授权二维码。'}
            </p>

            <p
              style={{
                fontSize: 12,
                color: 'var(--text-muted)',
                textAlign: 'center',
                margin: 0,
                maxWidth: '100%',
                overflowWrap: 'anywhere',
                wordBreak: 'break-all',
              }}
              data-testid="cloudsync-qr-caption"
            >
              {qrUrl.startsWith('data:image/') ? '等待扫码授权'
                : qrUrl
                  ? `等待扫码授权 · 授权链接：${qrUrl}`
                  : '等待 NAS 后端服务签发授权码'}
            </p>

            {/* Interactive authorization controls */}
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, justifyContent: 'center' }}>
              <button
                type="button"
                className="hg-btn hg-btn-primary hg-btn-sm"
                disabled={mutationBusy}
                onClick={onPollQrSession}
                data-testid="cloudsync-qr-poll-btn"
              >
                检查扫码状态
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={mutationBusy}
                onClick={onRefreshQrLive}
                data-testid="cloudsync-qr-refresh-live-btn"
              >
                刷新二维码
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {/* Phase 3: Connected State */}
      {state.phase === 'connected' && state.activeAccount ? (
        <div data-testid="cloudsync-connected-view">
          <div className="hg-dm-panel-head">
            <div className="hg-dm-panel-title-wrap">
              <span className="hg-dm-section-icon">
                <HyperGlassIcon name="plugin-backup" size={18} />
              </span>
              <div>
                <h2 className="hg-dm-panel-title">{providerMeta.workbenchTitle}</h2>
                <div
                  className="hg-status-chip hg-tabular-nums"
                  style={{
                    marginTop: 4,
                    fontSize: 12.5,
                    color: 'var(--text-secondary)',
                    overflowWrap: 'anywhere',
                    maxWidth: '100%',
                  }}
                  data-testid="cloudsync-active-account-name"
                >
                  当前账号：{state.activeAccount.accountName} · 容量 {state.activeAccount.quotaUsedText} /{' '}
                  {state.activeAccount.quotaTotalText} · App ID: {state.savedAppId}
                </div>
              </div>
            </div>

            <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
              <span
                className="hg-dm-status-pill hg-pill-ok"
                data-testid="cloudsync-connected-badge"
              >
                ● 已连接
              </span>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={loadingStatus || mutationBusy}
                onClick={onRefreshStatus}
                data-testid="cloudsync-refresh-btn"
              >
                {loadingStatus ? '刷新中…' : '刷新状态'}
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                onClick={onOpenChangeAppId}
                data-testid="cloudsync-change-appid-btn"
              >
                更换 App ID
              </button>
              <button
                id="cloudsync-open-logout-modal-btn"
                type="button"
                className="hg-btn hg-btn-sm"
                onClick={onOpenLogoutModal}
                data-testid="cloudsync-open-logout-modal-btn"
              >
                退出账号
              </button>
            </div>
          </div>

          {cleanupIncomplete ? (
            <div
              className="hg-modal-danger-box"
              style={{ marginTop: 10, marginBottom: 10 }}
              data-testid="cloudsync-cleanup-incomplete-banner"
            >
              上次退出时本地缓存尚未清理完毕，请点击「退出账号」重新勾选彻底清理并完成收尾。
            </div>
          ) : null}

          {liveLoaded && !poolReady ? (
            <div
              className="hg-modal-info-box"
              style={{ marginTop: 10, marginBottom: 10 }}
              data-testid="cloudsync-pool-warning"
            >
              数据池 /nas/pool0/&lt;owner&gt;/data 当前未就绪，本地目录选择和任务执行将受限。
            </div>
          ) : null}

          <div
            style={{
              display: 'flex',
              flexWrap: 'wrap',
              alignItems: 'center',
              justifyContent: 'flex-end',
              gap: 8,
              paddingTop: 4,
            }}
          >
            <button
              id="cloudsync-open-new-task-btn"
              type="button"
              className="hg-btn hg-btn-primary hg-btn-sm"
              onClick={onOpenCreateTaskModal}
              data-testid="cloudsync-open-new-task-btn"
            >
              <HyperGlassIcon name="plus" size={14} />
              <span>新建同步任务</span>
            </button>
          </div>
        </div>
      ) : null}

      {/* Phase 5: Exception Routing View */}
      {state.phase === 'exception' && state.exceptionType ? (
        (() => {
          const exc = getCloudExceptionPresentation(
            providerId,
            state.exceptionType,
            state.activeAccount?.accountName ?? null,
          );
          return (
            <div data-testid="cloudsync-exception-view">
              <div className="hg-dm-panel-head">
                <div className="hg-dm-panel-title-wrap">
                  <span className="hg-dm-section-icon">
                    <HyperGlassIcon name="shield-check" size={18} />
                  </span>
                  <div>
                    <h2 className="hg-dm-panel-title">{providerMeta.workbenchTitle}</h2>
                    {exc.accountName ? (
                      <div style={{ fontSize: 12.5, color: 'var(--text-muted)' }}>
                        关联账号：{exc.accountName}
                      </div>
                    ) : null}
                  </div>
                </div>
                <span
                  className="hg-dm-status-pill hg-pill-warn"
                  data-testid="cloudsync-exception-badge"
                >
                  {exc.badgeText}
                </span>
              </div>

              <div className="hg-modal-info-box" style={{ marginBottom: 12 }}>
                <p style={{ margin: 0 }} data-testid="cloudsync-exception-desc">
                  {exc.description}
                </p>
              </div>

              <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-primary"
                  disabled={mutationBusy}
                  onClick={() => onExceptionPrimaryAction(exc.primaryAction)}
                  data-testid="cloudsync-exception-primary-btn"
                >
                  {exc.primaryButtonLabel}
                </button>
                <button
                  type="button"
                  className="hg-btn"
                  disabled={loadingStatus || mutationBusy}
                  onClick={onRefreshStatus}
                  data-testid="cloudsync-refresh-btn"
                >
                  {loadingStatus ? '刷新中…' : '刷新状态'}
                </button>
              </div>
            </div>
          );
        })()
      ) : null}
    </section>
  );
};
