import { useCallback, useEffect, useState } from 'react';
import {
  buildHostPrivilegeChallengeTriplet, computeChallengeRemainingSec,
  normalizeDockerHostPrivilegeChallenge, type DockerHostPrivilegeChallenge,
} from '../lib/pluginWorkbenches';
import { HyperGlassCheckbox } from './HyperGlassCheckbox';

type Action = 'request' | 'revoke';
interface ModeStatus {
  state: 'DISABLED' | 'PENDING' | 'ENABLED';
  sshApproveCommand: string;
  pendingExpiresAtMs: number | null;
}
interface Response {
  developerMode?: ModeStatus;
  challenge?: DockerHostPrivilegeChallenge;
  confirmed?: boolean;
}
type Request = (path: string, payload?: object, signal?: AbortSignal) => Promise<Response>;

export function useInstallDeveloperMode(request: Request, isPreview: boolean) {
  const [status, setStatus] = useState<ModeStatus | null>(null);
  const [action, setAction] = useState<Action | null>(null);
  const [challenge, setChallenge] = useState<DockerHostPrivilegeChallenge | null>(null);
  const [receivedAt, setReceivedAt] = useState(0);
  const [now, setNow] = useState(0);
  const [checked, setChecked] = useState(false);
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [copyMessage, setCopyMessage] = useState('');

  const refresh = useCallback(async (signal?: AbortSignal) => {
    setBusy(true);
    setError('');
    setCopyMessage('');
    try {
      const result = await request('developer-mode', undefined, signal);
      if (!result.developerMode) throw new Error('无法读取开发者模式状态。');
      if (signal?.aborted) return null;
      setStatus(result.developerMode);
      return result.developerMode.state;
    } catch (err) {
      if (!signal?.aborted) {
        setStatus(null);
        setError(err instanceof Error ? err.message : '读取授权状态失败');
      }
      return null;
    } finally {
      if (!signal?.aborted) setBusy(false);
    }
  }, [request]);

  useEffect(() => {
    if (isPreview) return;
    const controller = new AbortController();
    void refresh(controller.signal);
    return () => controller.abort();
  }, [isPreview, refresh]);

  const delay = challenge ? Math.max(challenge.minDelaySec, action === 'request' ? 3 : 1) : 0;
  const remaining = computeChallengeRemainingSec(now, receivedAt + delay * 1000);
  const expired = Boolean(challenge && now >= receivedAt + challenge.ttlSec * 1000);
  useEffect(() => {
    if (!challenge || expired) return;
    const timer = window.setInterval(() => setNow(Date.now()), 250);
    return () => window.clearInterval(timer);
  }, [challenge, expired]);

  async function open() {
    if (busy || !status || status.state === 'PENDING') return;
    const nextAction = status.state === 'ENABLED' ? 'revoke' : 'request';
    setAction(nextAction);
    setChallenge(null);
    setChecked(false);
    setAcknowledged(false);
    setError('');
    setBusy(true);
    try {
      const result = await request(`developer-mode/${nextAction}/init`, {});
      const next = normalizeDockerHostPrivilegeChallenge(result.challenge, nextAction);
      if (!next) throw new Error('无法取得授权凭证，请关闭弹窗后重试。');
      const start = Date.now();
      setReceivedAt(start);
      setNow(start);
      setChallenge(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : '发起授权失败');
    } finally {
      setBusy(false);
    }
  }

  async function acknowledge(value: boolean) {
    setChecked(value);
    if (!value || acknowledged || !challenge) return;
    setBusy(true);
    setError('');
    try {
      const result = await request('developer-mode/request/confirm', {
        ...buildHostPrivilegeChallengeTriplet(challenge), confirmed: true,
      });
      if (!result.confirmed) throw new Error('服务端未确认风险提示，请重新勾选。');
      setAcknowledged(true);
    } catch (err) {
      setChecked(false);
      setError(err instanceof Error ? err.message : '确认风险提示失败');
    } finally {
      setBusy(false);
    }
  }

  const canSubmit = Boolean(challenge && !expired && !busy && remaining === 0
    && (action === 'revoke' || (checked && acknowledged)));
  async function update(path: string, payload: object) {
    setBusy(true);
    setError('');
    setCopyMessage('');
    try {
      const result = await request(`developer-mode/${path}`, payload);
      if (!result.developerMode) throw new Error('无法读取更新后的授权状态。');
      setStatus(result.developerMode);
      setAction(null);
      setChallenge(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : '更新授权状态失败');
    } finally {
      setBusy(false);
    }
  }
  async function close() {
    if (busy) return;
    setBusy(true);
    if (challenge && !expired) {
      await request(`developer-mode/${action}/cancel`, buildHostPrivilegeChallengeTriplet(challenge)).catch(() => {});
    }
    await refresh();
    setAction(null);
    setChallenge(null);
  }

  async function copyCommand() {
    if (!status?.sshApproveCommand) return;
    try {
      await navigator.clipboard.writeText(status.sshApproveCommand);
      setCopyMessage('命令已复制。');
    } catch {
      setCopyMessage('请选中并复制上方命令。');
    }
  }
  return {
    status, action, checked, busy, error, expired, remaining, canSubmit, copyMessage,
    ready: Boolean(challenge), refresh, open, close, acknowledge, copyCommand,
    cancelPending: () => update('pending/cancel', {}),
    submit: () => canSubmit && action && challenge && update(action, buildHostPrivilegeChallengeTriplet(challenge)),
  };
}

type Mode = ReturnType<typeof useInstallDeveloperMode>;

export function DeveloperModeControl({ mode, disabled, isPreview }: { mode: Mode; disabled: boolean; isPreview: boolean }) {
  const state = mode.status?.state;
  const enabled = state === 'ENABLED';
  return (
    <>
      <label className="hg-ups-switch-label" htmlFor="install-developer-mode-switch">
        <span className="hg-ups-switch-copy">
          <span className="hg-ups-switch-title">开发者模式</span>
          <span className="hg-ups-switch-note">
            {isPreview ? '连接 NAS 后可申请开启。' : enabled ? '已开启，可手动安装第三方插件，也可添加或启用软件源。'
              : state === 'PENDING' ? '等待 NAS 机主通过 root SSH 授权。'
              : state === 'DISABLED' ? '已关闭，手动安装仅接受本仓库签名的插件包。'
              : mode.busy ? '正在读取授权状态…' : '授权状态暂不可用。'}
          </span>
        </span>
        <span className="hg-ups-switch-control">
          <input id="install-developer-mode-switch" type="checkbox" role="switch" aria-label="开发者模式"
            className="hg-ups-checkbox" checked={enabled}
            disabled={disabled || mode.busy || !state || state === 'PENDING' || isPreview}
            onChange={() => void mode.open()} />
          <span className="hg-ups-slider" aria-hidden="true" />
        </span>
      </label>
      {state === 'PENDING' && (
        <div className="hg-modal-info-box hg-manual-install-body">
          <p>请在 NAS 的 root SSH 终端执行以下命令，然后刷新授权状态。
            {mode.status?.pendingExpiresAtMs ? `命令有效至 ${new Date(mode.status.pendingExpiresAtMs).toLocaleTimeString()}。` : ''}
          </p>
          <code style={{ overflowWrap: 'anywhere', userSelect: 'all' }}>{mode.status?.sshApproveCommand}</code>
          <div className="hg-wb-actions">
            <button type="button" className="hg-btn hg-btn-sm" onClick={() => void mode.copyCommand()}>复制命令</button>
            <button id="install-developer-mode-refresh" type="button" className="hg-btn hg-btn-sm" disabled={mode.busy || disabled}
              onClick={() => void mode.refresh()}>刷新授权状态</button>
            <button type="button" className="hg-btn hg-btn-sm" disabled={mode.busy || disabled}
              onClick={() => void mode.cancelPending()}>取消申请</button>
          </div>
          {mode.copyMessage && <p role="status">{mode.copyMessage}</p>}
        </div>
      )}
      {!mode.action && mode.error && (
        <div role="alert" className="hg-manual-install-body">
          <p className="hg-install-error">{mode.error}</p>
          {state !== 'PENDING' && <button type="button" className="hg-btn hg-btn-sm" disabled={mode.busy || disabled}
            onClick={() => void mode.refresh()}>刷新授权状态</button>}
        </div>
      )}
    </>
  );
}

export function DeveloperModeWarning({ mode }: { mode: Mode }) {
  return (
    <div className="hg-manual-install-body">
      {mode.action === 'request' ? <>
        <div className="hg-modal-danger-box" role="alert">
          <strong>安装第三方插件有风险</strong>
          <div>第三方插件可能读取或修改 NAS 上的文件和系统配置。未签名包无法验证发布者身份，请确认你信任安装包的来源。</div>
        </div>
        <p>已签名插件升级或重装须使用同一签名。新旧版本均未签名时，每次覆盖都需再次确认。卸载后重新安装，可以更换签名。</p>
        <p>提交申请后，需要在 NAS 的 root SSH 终端批准一次性授权码。</p>
        <HyperGlassCheckbox id="install-developer-mode-ack" checked={mode.checked}
          disabled={mode.busy || !mode.ready || mode.expired} onChange={value => void mode.acknowledge(value)}
          label="我已了解安装第三方及未签名插件的风险，并愿意承担后果。" />
      </> : <p>关闭后，手动安装仅接受本仓库签名的插件包。已安装的插件和已启用的软件源可以继续使用。添加软件源或重新启用已停用的源，需要再次开启开发者模式。</p>}
      {(mode.error || mode.expired) && <p role="alert" className="hg-install-error">
        {mode.error || '本次确认已过期，请关闭弹窗后重试。'}
      </p>}
    </div>
  );
}
