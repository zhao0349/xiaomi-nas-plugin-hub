import { useMemo, useRef } from 'react';
import {
  extractApiErrorCode,
  formatDeveloperModeExpiry,
  normalizeDeveloperModePayload,
} from '../lib/developerModeState';
import {
  normalizeRootApprovalChallenge,
  type RootApprovalChallenge,
} from '../lib/rootApprovalState';
import {
  useRootApprovalFlow,
  type RootApprovalApi,
  type RootApprovalFlowCopy,
} from '../lib/useRootApprovalFlow';
import { HyperGlassCheckbox } from './HyperGlassCheckbox';
import { useToast } from './NotificationCenterProvider';

interface Response {
  developerMode?: unknown;
  challenge?: RootApprovalChallenge;
  confirmed?: boolean;
}

type Request = (path: string, payload?: object, signal?: AbortSignal) => Promise<Response>;

const DEVELOPER_MODE_COPY: RootApprovalFlowCopy = {
  detectedEnabled: '检测到开发者模式已通过 root SSH 批准开启。',
  pendingExpiredOnExpiry: '开发者模式 SSH 授权码已过期，当前保持关闭状态。',
  pendingExpiredOnSilent: '开发者模式待审批申请已过期或取消，当前保持关闭状态。',
  pendingExpiredOnManual: '当前没有待审批的开发者模式申请，保持关闭状态。',
  formatPendingStillWaiting: (sec) =>
    `已刷新状态，当前仍等待 root SSH 批准（剩余有效期 ${sec} 秒）。`,
  fetchStatusFailed: '读取授权状态失败',
  initRequestFailed: '发起授权失败',
  initRevokeFailed: '发起授权失败',
  requestExpiredInModal: '本次确认凭证已失效或过期，请关闭弹窗后重新打开再试。',
  revokeExpiredInModal: '本次确认凭证已失效或过期，请关闭弹窗后重新打开再试。',
  confirmNotAcked: '服务端未确认风险提示，请重新勾选。',
  confirmFailedInvalidated: '确认风险提示失败',
  confirmFailedRetryable: '确认风险提示失败',
  submitRequestInvalidated: '更新授权状态失败',
  submitRequestFailed: '更新授权状态失败',
  submitRevokeInvalidated: '更新授权状态失败',
  submitRevokeFailed: '更新授权状态失败',
  formatRequestSubmittedPending: (pendingCode) =>
    pendingCode
      ? `已生成一次性授权码 ${pendingCode}（10 分钟内有效），请在下方高亮栏复制 SSH 命令完成授权。`
      : '已提交开发者模式申请，请在下方高亮栏复制 SSH 命令完成授权。',
  requestSubmittedUpdated: '开发者模式状态已更新。',
  requestSubmittedFallbackRefresh: '无法读取更新后的授权状态。',
  revokeSubmitted: '已关闭开发者模式。',
  cancelPendingSucceeded: '已取消开发者模式申请。',
  cancelPendingFailed: '取消申请失败',
  copyCommandEmpty: () => '当前没有可复制的 SSH 授权命令，请先刷新状态。',
  copyCommandCopied: () => '已复制 SSH 授权命令，请在 root SSH 终端执行。',
  copyCommandFallback: (cmd) => `请手动复制 SSH 授权命令：${cmd}`,
};

export function useInstallDeveloperMode(request: Request) {
  const requestRef = useRef(request);
  requestRef.current = request;
  const toast = useToast();

  const api = useMemo<RootApprovalApi>(
    () => ({
      fetchStatus: async ({ signal }) => {
        try {
          const result = await requestRef.current('developer-mode', undefined, signal);
          const next = normalizeDeveloperModePayload(result.developerMode);
          if (!next) {
            return { ok: false, error: '无法读取开发者模式状态。' };
          }
          return { ok: true, data: { status: next } };
        } catch (err) {
          return {
            ok: false,
            error: err instanceof Error ? err.message : '读取授权状态失败',
            errorCode: extractApiErrorCode(err),
          };
        }
      },
      initChallenge: async (nextAction) => {
        try {
          const result = await requestRef.current(`developer-mode/${nextAction}/init`, {});
          const next = normalizeRootApprovalChallenge(result.challenge, nextAction);
          if (!next) {
            return { ok: false, error: '无法取得授权凭证，请关闭弹窗后重试。' };
          }
          return { ok: true, data: { challenge: next } };
        } catch (err) {
          return {
            ok: false,
            error: err instanceof Error ? err.message : '发起授权失败',
            errorCode: extractApiErrorCode(err),
          };
        }
      },
      confirmRequest: async (triplet) => {
        try {
          const result = await requestRef.current('developer-mode/request/confirm', {
            ...triplet,
            confirmed: true,
          });
          return { ok: true, data: { confirmed: Boolean(result.confirmed) } };
        } catch (err) {
          return {
            ok: false,
            error: err instanceof Error ? err.message : '确认风险提示失败',
            errorCode: extractApiErrorCode(err),
          };
        }
      },
      submitAction: async (activeAction, triplet) => {
        try {
          const result = await requestRef.current(`developer-mode/${activeAction}`, triplet);
          const next = normalizeDeveloperModePayload(result.developerMode);
          if (!next) {
            return { ok: false, error: '无法读取更新后的授权状态。' };
          }
          return { ok: true, data: { status: next } };
        } catch (err) {
          return {
            ok: false,
            error: err instanceof Error ? err.message : '更新授权状态失败',
            errorCode: extractApiErrorCode(err),
          };
        }
      },
      cancelChallenge: async (activeAction, triplet) => {
        await requestRef.current(`developer-mode/${activeAction}/cancel`, triplet);
      },
      cancelPending: async () => {
        try {
          const result = await requestRef.current('developer-mode/pending/cancel', {});
          const next = normalizeDeveloperModePayload(result.developerMode);
          if (!next) {
            return { ok: false, error: '无法读取更新后的授权状态。' };
          }
          return { ok: true, data: { status: next } };
        } catch (err) {
          return {
            ok: false,
            error: err instanceof Error ? err.message : '取消申请失败',
            errorCode: extractApiErrorCode(err),
          };
        }
      },
    }),
    [],
  );

  const flow = useRootApprovalFlow({
    autoFetchOnMount: true,
    errorCodePrefix: 'DEVELOPER_MODE',
    scrollContainerSelector: '.hg-modal-body',
    scrollGapPx: 12,
    api,
    copy: DEVELOPER_MODE_COPY,
    notify: toast,
  });

  return {
    status: flow.status,
    pendingRemainingSec: flow.pendingRemainingSec,
    syncUiMode: flow.syncUiMode,
    mutationBusy: flow.mutationBusy,
    statusError: flow.statusError,
    action: flow.action,
    checked: flow.checked,
    modalLoading: flow.modalLoading,
    confirmSending: flow.confirmSending,
    submitting: flow.submitting,
    invalidated: flow.invalidated,
    modalError: flow.modalError,
    expired: flow.expired,
    remaining: flow.remaining,
    canSubmit: flow.canSubmit,
    ready: flow.ready,
    bannerRef: flow.bannerRef,
    bannerHighlighted: flow.bannerHighlighted,
    refresh: flow.refresh,
    open: flow.open,
    close: flow.close,
    acknowledge: flow.acknowledge,
    copyCommand: flow.copyCommand,
    cancelPending: flow.cancelPending,
    submit: flow.submit,
  };
}

type Mode = ReturnType<typeof useInstallDeveloperMode>;

export function DeveloperModeControl({ mode, disabled }: { mode: Mode; disabled: boolean }) {
  const state = mode.status?.state;
  const enabled = state === 'ENABLED';
  const busy = disabled || mode.mutationBusy;
  const refreshingManual = mode.syncUiMode === 'manual';
  const initialLoading = !state && mode.syncUiMode === 'initial';

  return (
    <>
      <label className="hg-ups-switch-label" htmlFor="install-developer-mode-switch">
        <span className="hg-ups-switch-copy">
          <span className="hg-ups-switch-title">开发者模式</span>
          <span className="hg-ups-switch-note">
            {enabled
              ? '已开启，可手动安装第三方插件，也可添加或启用软件源。'
              : state === 'PENDING'
                ? '等待 NAS 机主通过 root SSH 授权。'
                : state === 'DISABLED'
                  ? '已关闭，手动安装仅接受本仓库签名的插件包。'
                  : initialLoading
                    ? '正在读取授权状态…'
                    : '授权状态暂不可用。'}
          </span>
        </span>
        <span className="hg-ups-switch-control">
          <input
            id="install-developer-mode-switch"
            type="checkbox"
            role="switch"
            aria-label="开发者模式"
            className="hg-ups-checkbox"
            checked={enabled}
            disabled={busy || !state || state === 'PENDING'}
            onChange={() => void mode.open()}
          />
          <span className="hg-ups-slider" aria-hidden="true" />
        </span>
      </label>

      {state === 'PENDING' && mode.status && (
        <div
          id="install-developer-mode-banner"
          ref={mode.bannerRef}
          tabIndex={-1}
          role="status"
          data-testid="hub-developer-mode-banner"
          className={`hg-modal-warn-box hg-dev-mode-banner${mode.bannerHighlighted ? ' is-attention-highlight' : ''}`}
        >
          <div className="hg-dev-mode-banner-head">
            <span className="hg-dm-status-pill hg-pill-warn">等待 root SSH 带外授权</span>
            <span>
              授权验证码：
              <code
                className="hg-tabular-nums hg-host-priv-code-chip"
                data-testid="hub-developer-mode-pending-code"
              >
                {mode.status.pendingCode}
              </code>
              <span
                className="hg-tabular-nums"
                data-testid="hub-developer-mode-pending-countdown"
              >
                {mode.pendingRemainingSec > 0
                  ? ` · 剩余有效期 ${mode.pendingRemainingSec} 秒`
                  : mode.syncUiMode === 'expiry' || mode.syncUiMode === 'manual'
                    ? ' · 授权码已到期，正在同步状态…'
                    : ' · 授权码可能已过期，请刷新状态或重新申请'}
              </span>
            </span>
          </div>
          <div className="hg-dev-mode-banner-note">
            请在 NAS 的 root SSH 终端执行：
            <code className="hg-tabular-nums hg-host-priv-cmd-code">
              {mode.status.sshApproveCommand}
            </code>
          </div>
          <div className="hg-wb-actions">
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={busy}
              onClick={() => void mode.copyCommand()}
              data-testid="hub-developer-mode-copy-cmd-btn"
            >
              复制 SSH 命令
            </button>
            <button
              id="install-developer-mode-refresh"
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={refreshingManual || busy}
              onClick={() => void mode.refresh({ reason: 'manual' })}
              data-testid="hub-developer-mode-refresh-btn"
            >
              {refreshingManual ? '刷新中…' : '刷新状态'}
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={busy}
              onClick={() => void mode.cancelPending()}
              data-testid="hub-developer-mode-cancel-btn"
            >
              取消申请
            </button>
          </div>
        </div>
      )}

      {state === 'ENABLED' && mode.status && (
        <div
          role="status"
          data-testid="hub-developer-mode-enabled-banner"
          className="hg-modal-danger-box hg-dev-mode-banner"
        >
          <div className="hg-dev-mode-banner-head">
            <span className="hg-dm-status-pill hg-pill-danger">开发者模式已开启</span>
            <span>{`已通过 root SSH 批准开启 · ${formatDeveloperModeExpiry(mode.status)}`}</span>
          </div>
          <div className="hg-dev-mode-banner-note">
            关闭后仅阻止手动安装第三方插件、添加源或重新启用已停用源，不会影响已安装插件和已启用软件源继续使用。
          </div>
        </div>
      )}

      {!mode.action && mode.statusError && (
        <div role="alert" className="hg-manual-install-body">
          <p className="hg-install-error">{mode.statusError}</p>
          {state !== 'PENDING' && (
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={refreshingManual || busy}
              onClick={() => void mode.refresh({ reason: 'manual' })}
            >
              {refreshingManual ? '刷新中…' : '刷新状态'}
            </button>
          )}
        </div>
      )}
    </>
  );
}

export function DeveloperModeWarning({ mode }: { mode: Mode }) {
  const showError = Boolean(mode.modalError || mode.invalidated || mode.expired);
  return (
    <div className="hg-manual-install-body">
      {mode.action === 'request' ? (
        <>
          <div className="hg-modal-danger-box" role="alert">
            <div style={{ fontWeight: 600, marginBottom: 4 }}>高风险操作提醒</div>
            <div>
              第三方插件可能读取或修改 NAS 上的文件和系统配置，其注册的系统服务也可能以 root 权限运行。未签名包无法验证发布者身份，请务必确认安装包与软件源均来自你信任的发布者。
            </div>
          </div>
          <div className="hg-modal-info-box" style={{ lineHeight: 1.6 }}>
            <div>
              <strong>开启后会发生什么：</strong>
              <span>
                允许在手动安装中上传第三方签名或未签名插件包（含同格式 .zip 开发包），并在「自定义源」中添加第三方 HTTPS 软件源或重新启用已停用的源。
              </span>
            </div>
            <div style={{ marginTop: 8 }}>
              <strong>仍保留的保护与生效方式：</strong>
              <span>
                已签名插件升级或重装仍须使用同一签名；新旧版本均未签名时每次覆盖仍需再次确认；卸载后重新安装可更换签名。本次点击确认后仅进入等待批准状态，还需在 10 分钟内通过 root SSH 执行授权命令才会正式开启。
              </span>
            </div>
          </div>
          <div className="hg-modal-info-box">
            <HyperGlassCheckbox
              id="install-developer-mode-ack"
              checked={mode.checked}
              disabled={
                mode.modalLoading ||
                !mode.ready ||
                mode.invalidated ||
                mode.expired ||
                mode.confirmSending ||
                mode.submitting
              }
              onChange={(value) => void mode.acknowledge(value)}
              label="我已了解安装第三方及未签名插件的风险，并愿意承担后果。"
            />
          </div>
        </>
      ) : (
        <div className="hg-modal-info-box" style={{ lineHeight: 1.6 }}>
          <div>
            <strong>关闭开发者模式后：</strong>
          </div>
          <ul style={{ margin: '6px 0 0 18px', padding: 0 }}>
            <li>手动安装将仅接受本仓库签名的插件包；</li>
            <li>已安装的插件和已启用的软件源可以继续使用；</li>
            <li>添加新软件源或重新启用已停用的源时，需重新申请并通过 root SSH 批准开启。</li>
          </ul>
        </div>
      )}
      {showError && (
        <div
          className="hg-modal-danger-box"
          role="alert"
          data-testid="hub-developer-mode-modal-error"
        >
          {mode.modalError || '本次确认凭证已失效或过期，请关闭弹窗后重新打开再试。'}
        </div>
      )}
    </div>
  );
}
