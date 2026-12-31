import React, { useCallback, useEffect, useState } from 'react';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { SegmentedControl } from '../../components/SegmentedControl';
import {
  extractActiveOperationFromPayload,
  type OperationSnapshot,
} from '../../lib/operationState';
import { formatBackendUnavailableMessage } from '../../lib/pluginWorkbenches';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../lib/workbenchClient';
import {
  DEFAULT_DOCKER_LOG_TAIL,
  DOCKER_LOG_TAIL_OPTIONS,
  normalizeDockerContainersList,
  parseContainerUpgradeConfirmPayload,
  resolveDockerContainerRemoveEligibility,
  resolveDockerContainerUpgradeEligibility,
  type DockerContainerItem,
  type DockerContainerUpgradeConfirmPayload,
  type DockerLogTailOption,
} from './model';

export interface UseContainerActionModalsOptions {
  containers: DockerContainerItem[];
  setContainers: React.Dispatch<React.SetStateAction<DockerContainerItem[]>>;
  setSelectedIds: React.Dispatch<React.SetStateAction<string[]>>;
  containersRevisionRef: React.MutableRefObject<number>;
  mountedRef: React.MutableRefObject<boolean>;
  mutationBusy: boolean;
  setMutationBusy: React.Dispatch<React.SetStateAction<boolean>>;
  setStatusNotice: (notice: string | null) => void;
  fetchLiveOverview: (opts?: { clearNoticeOnSuccess?: boolean }) => Promise<boolean>;
  fetchLiveTopology: (opts?: {
    clearNoticeOnSuccess?: boolean;
    targets?: 'volumes' | 'networks' | 'both';
    silentErrors?: boolean;
  }) => Promise<boolean>;
  recordIncomingOperation: (op: OperationSnapshot) => void;
  scheduleNotificationRefresh: () => void;
}

export function useContainerActionModals({
  containers,
  setContainers,
  setSelectedIds,
  containersRevisionRef,
  mountedRef,
  mutationBusy,
  setMutationBusy,
  setStatusNotice,
  fetchLiveOverview,
  fetchLiveTopology,
  recordIncomingOperation,
  scheduleNotificationRefresh,
}: UseContainerActionModalsOptions) {
  const [logContainer, setLogContainer] = useState<DockerContainerItem | null>(null);
  const [logTail, setLogTail] = useState<DockerLogTailOption>(DEFAULT_DOCKER_LOG_TAIL);
  const [logRefreshNonce, setLogRefreshNonce] = useState<number>(0);
  const [liveLogsText, setLiveLogsText] = useState<string | null>(null);
  const [liveLogsLoading, setLiveLogsLoading] = useState<boolean>(false);

  const [removeContainerTarget, setRemoveContainerTarget] = useState<DockerContainerItem | null>(null);
  const [removeContainerError, setRemoveContainerError] = useState<string | null>(null);

  const [protectedRestartTarget, setProtectedRestartTarget] = useState<DockerContainerItem | null>(null);
  const [protectedRestartChecked, setProtectedRestartChecked] = useState(false);
  const [protectedRestartError, setProtectedRestartError] = useState<string | null>(null);

  const [upgradeTarget, setUpgradeTarget] = useState<DockerContainerItem | null>(null);
  const [upgradeImageInput, setUpgradeImageInput] = useState('');
  const [upgradeForceRecreate, setUpgradeForceRecreate] = useState(false);
  const [upgradeModalError, setUpgradeModalError] = useState<string | null>(null);
  const [upgradeHighRiskConfirm, setUpgradeHighRiskConfirm] =
    useState<DockerContainerUpgradeConfirmPayload | null>(null);
  const [upgradeHighRiskChecked, setUpgradeHighRiskChecked] = useState(false);

  useEffect(() => {
    if (!logContainer) {
      setLiveLogsText(null);
      setLiveLogsLoading(false);
      return;
    }
    if (typeof window === 'undefined') {
      setLiveLogsText('尚未连接到容器实时日志接口，暂无法读取容器日志。');
      setLiveLogsLoading(false);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setLiveLogsLoading(false);
      setLiveLogsText('尚未连接到容器实时日志接口，暂无法读取容器日志。');
      return;
    }
    const controller = new AbortController();
    setLiveLogsLoading(true);
    setLiveLogsText(null);
    const logsPath = `/api/containers/logs?id=${encodeURIComponent(logContainer.id)}&tail=${logTail}`;
    void workbenchApiGet<{ ok?: boolean; logs?: string; error?: string }>(ctx, logsPath, {
      timeoutMs: 6000,
      signal: controller.signal,
    }).then((res) => {
      if (controller.signal.aborted) {
        return;
      }
      setLiveLogsLoading(false);
      if (!res.ok || !res.data || res.data.ok !== true) {
        setLiveLogsText(
          res.timedOut
            ? '读取容器实时日志超时，请稍后重试。'
            : res.error || '读取容器实时日志失败，请稍后重试。',
        );
        return;
      }
      setLiveLogsText(
        typeof res.data.logs === 'string' && res.data.logs.trim()
          ? res.data.logs
          : '(容器暂无日志输出)',
      );
    });
    return () => {
      controller.abort();
    };
  }, [logContainer, logTail, logRefreshNonce]);

  const handleCloseLogsModal = () => {
    setLogContainer(null);
  };

  const handleOpenRemoveContainerModal = (container: DockerContainerItem) => {
    const eligibility = resolveDockerContainerRemoveEligibility(container);
    if (!eligibility.allowed) {
      setStatusNotice(eligibility.reason);
      return;
    }
    setRemoveContainerTarget(container);
    setRemoveContainerError(null);
  };

  const handleCloseRemoveContainerModal = () => {
    if (mutationBusy) {
      return;
    }
    setRemoveContainerTarget(null);
    setRemoveContainerError(null);
  };

  const handleConfirmRemoveContainer = async () => {
    if (!removeContainerTarget) {
      return;
    }
    const target = containers.find((c) => c.id === removeContainerTarget.id) ?? removeContainerTarget;
    const eligibility = resolveDockerContainerRemoveEligibility(target);
    if (!eligibility.allowed) {
      setRemoveContainerError(eligibility.reason);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setRemoveContainerError(formatBackendUnavailableMessage(`删除容器「${target.name}」`));
      return;
    }
    setMutationBusy(true);
    setRemoveContainerError(null);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; containers?: unknown[] }>(
        ctx,
        '/api/containers/action',
        { id: target.id, action: 'remove' },
      );
      if (!mountedRef.current) {
        return;
      }
      if (!res.ok) {
        setRemoveContainerError(res.error || '删除容器失败');
        return;
      }
      const nextContainers = normalizeDockerContainersList(res.data?.containers);
      if (nextContainers) {
        containersRevisionRef.current += 1;
        setContainers(nextContainers);
        const validIds = new Set(nextContainers.map((c) => c.id));
        setSelectedIds((prev) => prev.filter((id) => validIds.has(id)));
        void fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'both', silentErrors: true });
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        if (!mountedRef.current) {
          return;
        }
      }
      if (logContainer?.id === target.id) {
        setLogContainer(null);
      }
      setRemoveContainerTarget(null);
      setRemoveContainerError(null);
      setStatusNotice(`已删除容器「${target.name}」（挂载目录与数据卷已保留）`);
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const handleOpenProtectedRestartModal = (container: DockerContainerItem) => {
    setProtectedRestartTarget(container);
    setProtectedRestartChecked(false);
    setProtectedRestartError(null);
  };

  const handleCloseProtectedRestartModal = () => {
    if (mutationBusy) {
      return;
    }
    setProtectedRestartTarget(null);
    setProtectedRestartChecked(false);
    setProtectedRestartError(null);
  };

  const handleConfirmProtectedRestart = async () => {
    if (!protectedRestartTarget) {
      return;
    }
    if (!protectedRestartChecked) {
      setProtectedRestartError('请先勾选高影响确认复选框后再继续');
      return;
    }
    const target = protectedRestartTarget;
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setProtectedRestartError(formatBackendUnavailableMessage(`重启核心容器「${target.name}」`));
      return;
    }
    setMutationBusy(true);
    setProtectedRestartError(null);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; containers?: unknown[] }>(
        ctx,
        '/api/containers/action',
        { id: target.id, action: 'restart', confirmProtectedRestart: true },
      );
      if (!mountedRef.current) {
        return;
      }
      if (!res.ok) {
        setProtectedRestartError(res.error || '重启系统核心容器失败');
        return;
      }
      const nextContainers = normalizeDockerContainersList(res.data?.containers);
      if (nextContainers) {
        containersRevisionRef.current += 1;
        setContainers(nextContainers);
        const validIds = new Set(nextContainers.map((c) => c.id));
        setSelectedIds((prev) => prev.filter((id) => validIds.has(id)));
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        if (!mountedRef.current) {
          return;
        }
      }
      setProtectedRestartTarget(null);
      setProtectedRestartChecked(false);
      setProtectedRestartError(null);
      setStatusNotice(`已发起系统核心容器「${target.name}」重启，原厂服务将在数秒内恢复`);
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const handleOpenUpgradeModal = (container: DockerContainerItem) => {
    const eligibility = resolveDockerContainerUpgradeEligibility(container);
    if (!eligibility.supported) {
      setStatusNotice(eligibility.reason);
      return;
    }
    setUpgradeTarget(container);
    setUpgradeImageInput(container.image);
    setUpgradeForceRecreate(false);
    setUpgradeModalError(null);
    setUpgradeHighRiskConfirm(null);
    setUpgradeHighRiskChecked(false);
  };

  const handleCloseUpgradeModal = () => {
    if (!mutationBusy) {
      setUpgradeTarget(null);
      setUpgradeModalError(null);
      setUpgradeHighRiskConfirm(null);
      setUpgradeHighRiskChecked(false);
    }
  };

  const handleSubmitContainerUpgrade = async () => {
    if (!upgradeTarget) {
      return;
    }
    const targetImg = upgradeImageInput.trim();
    if (!targetImg) {
      setUpgradeModalError('请输入目标镜像名称与标签');
      return;
    }
    if (upgradeHighRiskConfirm && !upgradeHighRiskChecked) {
      setUpgradeModalError('请先勾选高权限风险确认复选框后再继续');
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setUpgradeModalError(formatBackendUnavailableMessage(`升级容器「${upgradeTarget.name}」`));
      return;
    }
    setMutationBusy(true);
    setUpgradeModalError(null);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
          healthVerificationSummary?: string;
        }
      >(ctx, '/api/containers/upgrade', {
        id: upgradeTarget.id,
        targetImage: targetImg,
        confirmHighRiskUpgrade: Boolean(upgradeHighRiskConfirm && upgradeHighRiskChecked),
        forceRecreate: upgradeForceRecreate,
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        const highRiskPayload = parseContainerUpgradeConfirmPayload(res.data);
        if (highRiskPayload) {
          setUpgradeHighRiskConfirm(highRiskPayload);
          setUpgradeHighRiskChecked(false);
          setUpgradeModalError(null);
          return;
        }
        setUpgradeModalError(res.error || '容器升级启动失败');
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          recordIncomingOperation(acceptedOp);
        }
        const targetName = upgradeTarget.name;
        setUpgradeTarget(null);
        setUpgradeHighRiskConfirm(null);
        setUpgradeHighRiskChecked(false);
        setStatusNotice(`已转入后台执行容器「${targetName}」镜像升级，正在实时跟踪进度与健康核验`);
        return;
      }
      const targetName = upgradeTarget.name;
      const summary =
        typeof res.data.healthVerificationSummary === 'string' && res.data.healthVerificationSummary.trim()
          ? res.data.healthVerificationSummary.trim()
          : `容器「${targetName}」升级完成`;
      setUpgradeTarget(null);
      setUpgradeHighRiskConfirm(null);
      setUpgradeHighRiskChecked(false);
      scheduleNotificationRefresh();
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(summary);
    } finally {
      setMutationBusy(false);
    }
  };

  const resetContainerActionModals = useCallback(() => {
    setLogContainer(null);
    setLogTail(DEFAULT_DOCKER_LOG_TAIL);
    setLogRefreshNonce(0);
    setLiveLogsText(null);
    setLiveLogsLoading(false);
    setRemoveContainerTarget(null);
    setRemoveContainerError(null);
    setProtectedRestartTarget(null);
    setProtectedRestartChecked(false);
    setProtectedRestartError(null);
    setUpgradeTarget(null);
    setUpgradeImageInput('');
    setUpgradeForceRecreate(false);
    setUpgradeModalError(null);
    setUpgradeHighRiskConfirm(null);
    setUpgradeHighRiskChecked(false);
  }, []);

  return {
    logContainer,
    setLogContainer,
    logTail,
    setLogTail,
    triggerLogRefresh: () => setLogRefreshNonce((prev) => prev + 1),
    liveLogsText,
    liveLogsLoading,
    handleCloseLogsModal,
    resetContainerActionModals,
    removeContainerTarget,
    removeContainerError,
    handleOpenRemoveContainerModal,
    handleCloseRemoveContainerModal,
    handleConfirmRemoveContainer,
    protectedRestartTarget,
    protectedRestartChecked,
    setProtectedRestartChecked,
    protectedRestartError,
    setProtectedRestartError,
    handleOpenProtectedRestartModal,
    handleCloseProtectedRestartModal,
    handleConfirmProtectedRestart,
    upgradeTarget,
    upgradeImageInput,
    setUpgradeImageInput,
    upgradeForceRecreate,
    setUpgradeForceRecreate,
    upgradeModalError,
    setUpgradeModalError,
    upgradeHighRiskConfirm,
    upgradeHighRiskChecked,
    setUpgradeHighRiskChecked,
    handleOpenUpgradeModal,
    handleCloseUpgradeModal,
    handleSubmitContainerUpgrade,
  };
}

export interface ContainerActionModalsProps {
  containers: DockerContainerItem[];
  mutationBusy: boolean;
  logContainer: DockerContainerItem | null;
  logTail: DockerLogTailOption;
  liveLogsText: string | null;
  liveLogsLoading: boolean;
  onChangeLogTail: (tail: DockerLogTailOption) => void;
  onRefreshLogs: () => void;
  onCloseLogsModal: () => void;
  removeContainerTarget: DockerContainerItem | null;
  removeContainerError: string | null;
  onCloseRemoveContainerModal: () => void;
  onConfirmRemoveContainer: () => void;
  protectedRestartTarget: DockerContainerItem | null;
  protectedRestartChecked: boolean;
  protectedRestartError: string | null;
  onChangeProtectedRestartChecked: (checked: boolean) => void;
  onCloseProtectedRestartModal: () => void;
  onConfirmProtectedRestart: () => void;
  upgradeTarget: DockerContainerItem | null;
  upgradeImageInput: string;
  upgradeForceRecreate: boolean;
  upgradeModalError: string | null;
  upgradeHighRiskConfirm: DockerContainerUpgradeConfirmPayload | null;
  upgradeHighRiskChecked: boolean;
  onChangeUpgradeImageInput: (value: string) => void;
  onChangeUpgradeForceRecreate: (checked: boolean) => void;
  onChangeUpgradeHighRiskChecked: (checked: boolean) => void;
  onCloseUpgradeModal: () => void;
  onSubmitContainerUpgrade: () => void;
}

export const ContainerActionModals: React.FC<ContainerActionModalsProps> = ({
  containers,
  mutationBusy,
  logContainer,
  logTail,
  liveLogsText,
  liveLogsLoading,
  onChangeLogTail,
  onRefreshLogs,
  onCloseLogsModal,
  removeContainerTarget,
  removeContainerError,
  onCloseRemoveContainerModal,
  onConfirmRemoveContainer,
  protectedRestartTarget,
  protectedRestartChecked,
  protectedRestartError,
  onChangeProtectedRestartChecked,
  onCloseProtectedRestartModal,
  onConfirmProtectedRestart,
  upgradeTarget,
  upgradeImageInput,
  upgradeForceRecreate,
  upgradeModalError,
  upgradeHighRiskConfirm,
  upgradeHighRiskChecked,
  onChangeUpgradeImageInput,
  onChangeUpgradeForceRecreate,
  onChangeUpgradeHighRiskChecked,
  onCloseUpgradeModal,
  onSubmitContainerUpgrade,
}) => (
  <>
    {/* 3-Zone Container Logs Modal */}
    <HyperGlassModal
      isOpen={logContainer !== null}
      modalId="docker-logs-modal"
      title={logContainer ? `容器实时日志 · ${logContainer.name}` : '容器实时日志'}
      subtitle={logContainer ? `镜像：${logContainer.image}` : undefined}
      size="wide"
      triggerElementId={logContainer ? `docker-logs-btn-${logContainer.name}` : undefined}
      backdropTestId="docker-logs-modal"
      closeAriaLabel="关闭日志弹窗"
      onClose={onCloseLogsModal}
      footer={({ onRequestClose }) => (
        <button type="button" className="hg-btn" onClick={onRequestClose}>
          关闭
        </button>
      )}
    >
      {logContainer ? (
        <div className="hg-workbench-stack" style={{ gap: 10 }}>
          <div className="hg-wb-toolbar" data-testid="docker-logs-toolbar">
            <SegmentedControl
              role="radiogroup"
              ariaLabel="容器日志显示行数"
              dataTestId="docker-logs-tail-segmented"
              value={logTail}
              onChange={(nextId) => {
                if (nextId === '100' || nextId === '200' || nextId === '500') {
                  onChangeLogTail(nextId);
                }
              }}
              options={DOCKER_LOG_TAIL_OPTIONS}
            />
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={liveLogsLoading}
              onClick={onRefreshLogs}
              data-testid="docker-logs-refresh-btn"
            >
              <HyperGlassIcon name="refresh" size={14} className={liveLogsLoading ? 'hg-spin' : ''} />
              <span>{liveLogsLoading ? '读取中…' : '刷新日志'}</span>
            </button>
          </div>
          <pre className="hg-recessed-code hg-tabular-nums" data-testid="docker-logs-output">
            {liveLogsLoading
              ? '正在读取容器实时日志…'
              : (liveLogsText ?? '尚未连接到容器实时日志接口，暂无法读取容器日志。')}
          </pre>
        </div>
      ) : null}
    </HyperGlassModal>

    {/* 3-Zone Remove Docker Container Confirmation Modal */}
    <HyperGlassModal
      isOpen={removeContainerTarget !== null}
      modalId="docker-remove-container-modal"
      title={removeContainerTarget ? `确认删除容器 · ${removeContainerTarget.name}` : '确认删除容器'}
      subtitle="删除操作仅移除容器实例本身，挂载目录、命名数据卷与本地镜像均会保留"
      closeDisabled={mutationBusy}
      triggerElementId={
        removeContainerTarget
          ? `docker-remove-container-btn-${removeContainerTarget.name}`
          : undefined
      }
      backdropTestId="docker-remove-container-modal"
      dialogTestId="docker-remove-container-dialog"
      closeAriaLabel="关闭删除容器确认弹窗"
      onClose={onCloseRemoveContainerModal}
      footer={({ onRequestClose }) => {
        const liveTarget = removeContainerTarget
          ? containers.find((c) => c.id === removeContainerTarget.id) ?? removeContainerTarget
          : null;
        const blocked = !liveTarget || !resolveDockerContainerRemoveEligibility(liveTarget).allowed;
        return (
          <>
            <button
              type="button"
              className="hg-btn"
              disabled={mutationBusy}
              onClick={onRequestClose}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-danger"
              disabled={mutationBusy || blocked}
              onClick={onConfirmRemoveContainer}
              data-testid="docker-remove-container-confirm-btn"
            >
              {mutationBusy ? '正在删除…' : '确认删除'}
            </button>
          </>
        );
      }}
    >
      {removeContainerTarget ? (() => {
        const liveTarget =
          containers.find((c) => c.id === removeContainerTarget.id) ?? removeContainerTarget;
        const eligibility = resolveDockerContainerRemoveEligibility(liveTarget);
        return (
          <div className="hg-workbench-stack" style={{ gap: 12 }}>
            <div className="hg-modal-danger-box" role="alert">
              删除后将永久移除该容器实例的配置与容器可写层，操作不可撤销；已挂载的宿主机目录、命名 Docker 存储卷及本地镜像均会保留。
            </div>

            <div className="hg-modal-info-box hg-tabular-nums" style={{ overflowWrap: 'anywhere' }}>
              <div>
                <strong>容器名称：</strong>
                <span>{liveTarget.name}</span>
              </div>
              <div style={{ marginTop: 4, wordBreak: 'break-all' }}>
                <strong>容器 ID：</strong>
                <span>{liveTarget.id}</span>
              </div>
              <div style={{ marginTop: 4, wordBreak: 'break-all' }}>
                <strong>当前镜像：</strong>
                <span>{liveTarget.image}</span>
              </div>
              <div style={{ marginTop: 4 }}>
                <strong>当前状态：</strong>
                <span>
                  {liveTarget.state === 'running'
                    ? '运行中'
                    : liveTarget.state === 'restarting'
                      ? '重启中'
                      : '已停止'}
                </span>
              </div>
              {liveTarget.managedByHub ? (
                <div style={{ marginTop: 6 }}>
                  <strong>托管提示：</strong>
                  <span>该容器由 Plugin Hub 托管，建议优先在对应插件工作台管理或卸载。</span>
                </div>
              ) : null}
              {liveTarget.composeProject ? (
                <div style={{ marginTop: 6 }}>
                  <strong>编排提示：</strong>
                  <span>
                    该容器属于 Compose 编排栈「{liveTarget.composeProject}」，本次操作仅删除容器实例，不清理编排文件或卷数据。
                  </span>
                </div>
              ) : null}
              {!eligibility.allowed ? (
                <div style={{ marginTop: 6 }}>
                  <strong>当前不可删除：</strong>
                  <span>{eligibility.reason}</span>
                </div>
              ) : null}
            </div>

            {removeContainerError ? (
              <div
                className="hg-modal-danger-box"
                role="alert"
                data-testid="docker-remove-container-error"
              >
                {removeContainerError}
              </div>
            ) : null}
          </div>
        );
      })() : null}
    </HyperGlassModal>

    {/* 3-Zone Protected Container Restart Confirmation Modal */}
    <HyperGlassModal
      isOpen={protectedRestartTarget !== null}
      modalId="docker-protected-restart-modal"
      title={protectedRestartTarget ? `高影响操作确认 · 重启 ${protectedRestartTarget.name}` : '高影响操作确认'}
      subtitle="该容器为小米 NAS 原厂核心守护容器，重启期间原厂服务将短暂中断"
      closeDisabled={mutationBusy}
      triggerElementId={
        protectedRestartTarget
          ? `docker-protected-restart-btn-${protectedRestartTarget.name}`
          : undefined
      }
      backdropTestId="docker-protected-restart-modal"
      dialogTestId="docker-protected-restart-dialog"
      closeAriaLabel="关闭核心容器重启确认弹窗"
      onClose={onCloseProtectedRestartModal}
      footer={({ onRequestClose }) => (
        <>
          <button
            type="button"
            className="hg-btn"
            disabled={mutationBusy}
            onClick={onRequestClose}
          >
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-danger"
            disabled={mutationBusy || !protectedRestartChecked}
            onClick={onConfirmProtectedRestart}
            data-testid="docker-protected-restart-confirm-btn"
          >
            {mutationBusy ? '正在重启…' : '确认重启'}
          </button>
        </>
      )}
    >
      {protectedRestartTarget ? (
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          <div className="hg-modal-danger-box" role="alert">
            重启 miot_central 属于高影响操作，可能导致小米 NAS 原厂应用与 MiOT 守护服务短暂中断，已连接的客户端可能短暂重连。该容器仍受保护，禁止停止或删除。
          </div>

          <div className="hg-modal-info-box hg-tabular-nums" style={{ overflowWrap: 'anywhere' }}>
            <div>
              <strong>目标容器：</strong>
              <span>{protectedRestartTarget.name}</span>
            </div>
            <div style={{ marginTop: 4, wordBreak: 'break-all' }}>
              <strong>容器 ID：</strong>
              <span>{protectedRestartTarget.id}</span>
            </div>
            <div style={{ marginTop: 4, wordBreak: 'break-all' }}>
              <strong>当前镜像：</strong>
              <span>{protectedRestartTarget.image}</span>
            </div>
            <div style={{ marginTop: 4 }}>
              <strong>当前状态：</strong>
              <span>{protectedRestartTarget.statusText}</span>
            </div>
          </div>

          <HyperGlassCheckbox
            id="docker-protected-restart-confirm-checkbox"
            checked={protectedRestartChecked}
            disabled={mutationBusy}
            onChange={onChangeProtectedRestartChecked}
            label="我已了解重启 miot_central 将导致小米 NAS 原厂服务短暂中断，确认继续重启"
            testId="docker-protected-restart-confirm-checkbox"
          />

          {protectedRestartError ? (
            <div
              className="hg-modal-danger-box"
              role="alert"
              data-testid="docker-protected-restart-error"
            >
              {protectedRestartError}
            </div>
          ) : null}
        </div>
      ) : null}
    </HyperGlassModal>

    {/* 3-Zone Standalone Container Safe Upgrade Modal */}
    <HyperGlassModal
      isOpen={upgradeTarget !== null}
      modalId="docker-container-upgrade-modal"
      title={upgradeTarget ? `安全升级容器 · ${upgradeTarget.name}` : '安全升级容器'}
      subtitle="拉取目标镜像并沿用现有容器配置原地重建；启动失败时自动回滚至原备份容器，并保留旧镜像"
      triggerElementId={upgradeTarget ? `docker-upgrade-btn-${upgradeTarget.name}` : undefined}
      closeDisabled={mutationBusy}
      backdropTestId="docker-container-upgrade-modal"
      dialogTestId="docker-container-upgrade-dialog"
      closeAriaLabel="关闭容器升级弹窗"
      onClose={onCloseUpgradeModal}
      footer={({ onRequestClose }) => (
        <>
          <button
            type="button"
            className="hg-btn"
            disabled={mutationBusy}
            onClick={onRequestClose}
          >
            取消
          </button>
          <button
            type="button"
            className={`hg-btn ${upgradeHighRiskConfirm ? 'hg-btn-danger' : 'hg-btn-primary'}`}
            disabled={
              mutationBusy ||
              !upgradeImageInput.trim() ||
              Boolean(upgradeHighRiskConfirm && !upgradeHighRiskChecked)
            }
            onClick={onSubmitContainerUpgrade}
            data-testid="docker-upgrade-submit-btn"
          >
            {mutationBusy
              ? '正在提交升级…'
              : upgradeHighRiskConfirm
                ? '已知悉风险，立即升级'
                : '开始安全升级'}
          </button>
        </>
      )}
    >
      {upgradeTarget ? (
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          <div className="hg-modal-info-box hg-tabular-nums" style={{ lineHeight: 1.6 }}>
            <div>
              <strong>目标容器：</strong>
              <span>{upgradeTarget.name}</span>
            </div>
            <div>
              <strong>当前镜像：</strong>
              <span>{upgradeTarget.image}</span>
            </div>
            <div style={{ marginTop: 6 }}>
              <strong>回滚与数据边界提示：</strong>
              <span>
                {upgradeHighRiskConfirm?.volumeWarning ||
                  '升级失败自动回滚仅恢复原容器与旧镜像（旧镜像默认保留在本地），不会撤销新容器运行期间对挂载卷（Volume / Bind Mount）或数据库写入的数据变更。'}
              </span>
            </div>
          </div>

          <div>
            <label className="hg-field-label" htmlFor="docker-upgrade-target-image-input">
              目标镜像与标签
            </label>
            <input
              id="docker-upgrade-target-image-input"
              type="text"
              className="hg-input hg-tabular-nums"
              placeholder="输入镜像名称与标签（默认沿用当前标签检查最新摘要）"
              value={upgradeImageInput}
              disabled={mutationBusy}
              onChange={(e) => onChangeUpgradeImageInput(e.target.value)}
              data-testid="docker-upgrade-target-image-input"
            />
            <div className="hg-field-hint">
              可保留原标签以拉取同名最新构建，或手动修改为指定新版本标签。若摘要未变化且未勾选强制重建，将跳过停机重建。
            </div>
          </div>

          <HyperGlassCheckbox
            id="docker-upgrade-force-recreate-checkbox"
            checked={upgradeForceRecreate}
            disabled={mutationBusy}
            onChange={onChangeUpgradeForceRecreate}
            label="即使镜像摘要未变化也强制按原配置重建容器"
            testId="docker-upgrade-force-recreate-checkbox"
          />

          {upgradeHighRiskConfirm ? (
            <div className="hg-workbench-stack" style={{ gap: 10 }}>
              <div
                className="hg-modal-danger-box"
                role="alert"
                data-testid="docker-upgrade-high-risk-warning"
              >
                <div>
                  <strong>检测到已有高权限容器配置：</strong>
                  {upgradeHighRiskConfirm.message}
                </div>
                <div style={{ marginTop: 4 }}>{upgradeHighRiskConfirm.warning}</div>
              </div>
              {upgradeHighRiskConfirm.findings.map((finding) => (
                <div key={finding.category} className="hg-modal-info-box">
                  <strong>{finding.title}</strong>
                  {finding.summary ? (
                    <div style={{ marginTop: 4, fontSize: 12.5 }}>{finding.summary}</div>
                  ) : null}
                  {finding.items.length > 0 ? (
                    <ul style={{ margin: '6px 0 0 18px', padding: 0, fontSize: 12.5 }}>
                      {finding.items.map((item) => (
                        <li key={item} style={{ wordBreak: 'break-all' }}>
                          {item}
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </div>
              ))}
              <HyperGlassCheckbox
                id="docker-upgrade-high-risk-checkbox"
                checked={upgradeHighRiskChecked}
                disabled={mutationBusy}
                onChange={onChangeUpgradeHighRiskChecked}
                label="我已核对以上高权限能力与挂载卷非回滚说明，确认沿用原配置执行容器升级"
                testId="docker-upgrade-high-risk-checkbox"
              />
            </div>
          ) : null}

          {upgradeModalError ? (
            <div
              className="hg-modal-danger-box"
              role="alert"
              data-testid="docker-upgrade-modal-error"
            >
              {upgradeModalError}
            </div>
          ) : null}
        </div>
      ) : null}
    </HyperGlassModal>
  </>
);
