import type React from 'react';
import { useCallback, useMemo, useRef, useState } from 'react';
import {
  extractActiveOperationFromPayload,
  type OperationSnapshot,
} from '../../../frontend/src/lib/operationState';
import {
  parseHostPrivilegeConfirmPayload,
} from '../../../frontend/src/lib/pluginWorkbenches';
import {
  formatBackendUnavailableMessage,
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../../frontend/src/lib/workbenchClient';
import {
  normalizeComposeStackName,
  resolveComposeStackName,
  validateComposeStackName,
  validateComposeYaml,
} from '../../../frontend/src/utils/formValidators';
import { shouldConfirmComposeStackNameSwitch } from './composeDisplayModel';
import {
  addComposeDraftEnvRow,
  applyComposeEnvRevealUpdate,
  buildComposeEnvPayload,
  createComposeDraftFromDetail,
  createComposeSubmittedDraftSnapshot,
  createEmptyComposeDraft,
  isComposeDraftDirty,
  reconcileComposeDraftAfterDeploy,
  removeComposeDraftEnvRow,
  updateComposeDraftEnvRow,
  updateComposeDraftStackName,
  type ComposeDraftState,
  type ComposeSubmittedDraftSnapshot,
  type PendingComposeSwitchAction,
} from './composeDraftState';
import type { HostPrivConfirmState } from './hostPrivilegeModalState';
import {
  normalizeDockerComposeEnginePayload,
  normalizeDockerComposeStackDetail,
  type DockerComposeEngineStatus,
  type DockerComposeStackItem,
} from './model';
import type { PendingDockerOpContext } from './useDockerOverview';

export interface UseComposeWorkflowOptions {
  composeDraft: ComposeDraftState;
  setComposeDraft: React.Dispatch<React.SetStateAction<ComposeDraftState>>;
  composeCustomOpen: boolean;
  setComposeCustomOpen: React.Dispatch<React.SetStateAction<boolean>>;
  setActiveTab: React.Dispatch<React.SetStateAction<'containers' | 'images' | 'compose' | 'volumes'>>;
  composeEngine: DockerComposeEngineStatus | null;
  setComposeEngine: React.Dispatch<React.SetStateAction<DockerComposeEngineStatus | null>>;
  composeEngineRevisionRef: React.MutableRefObject<number>;
  pendingOpContextRef: React.MutableRefObject<Map<string, PendingDockerOpContext>>;
  hostPrivConfirm: HostPrivConfirmState | null;
  setHostPrivConfirm: React.Dispatch<React.SetStateAction<HostPrivConfirmState | null>>;
  setMutationBusy: React.Dispatch<React.SetStateAction<boolean>>;
  setStatusNotice: (msg: string | null) => void;
  scheduleNotificationRefresh: () => void;
  fetchLiveOverview: (opts?: { clearNoticeOnSuccess?: boolean }) => Promise<boolean>;
  fetchLiveComposeEngine: (opts?: { clearNoticeOnSuccess?: boolean }) => Promise<boolean>;
  recordIncomingOperation: (op: OperationSnapshot) => void;
}

export function useComposeWorkflow(options: UseComposeWorkflowOptions) {
  const {
    composeDraft,
    setComposeDraft,
    setComposeCustomOpen,
    setActiveTab,
    composeEngine,
    setComposeEngine,
    composeEngineRevisionRef,
    pendingOpContextRef,
    hostPrivConfirm,
    setHostPrivConfirm,
    setMutationBusy,
    setStatusNotice,
    scheduleNotificationRefresh,
    fetchLiveOverview,
    fetchLiveComposeEngine,
    recordIncomingOperation,
  } = options;

  const [composeStackLoading, setComposeStackLoading] = useState(false);
  const [pendingComposeSwitch, setPendingComposeSwitch] =
    useState<PendingComposeSwitchAction | null>(null);
  const [composeDownTarget, setComposeDownTarget] = useState<DockerComposeStackItem | null>(null);
  const [composeDownRemoveConfig, setComposeDownRemoveConfig] = useState(false);
  const composeEnvRowSeqRef = useRef(0);
  const composeLoadSeqRef = useRef(0);
  const selectedComposeStack = composeDraft.selectedStack;
  const composeStackName = composeDraft.stackName;
  const composeYaml = composeDraft.yaml;
  const composeEnvRows = composeDraft.envRows;
  const composeEnvRevealed = composeDraft.envRevealed;
  const composeStackHasSourceYaml = composeDraft.hasSourceYaml;
  const composeStackPendingCandidate = composeDraft.pendingCandidate;
  const composeDraftDirty = useMemo(() => isComposeDraftDirty(composeDraft), [composeDraft]);
  const [composeEnginePanelExpanded, setComposeEnginePanelExpanded] = useState(false);
  const [pendingStackNameFill, setPendingStackNameFill] = useState<string | null>(null);
  const [composeCustomUrl, setComposeCustomUrl] = useState('');
  const [composeCustomSha256, setComposeCustomSha256] = useState('');
  const [composeStackError, setComposeStackError] = useState<string | null>(null);
  const [composeYamlError, setComposeYamlError] = useState<string | null>(null);

  const resetComposeWorkflowState = useCallback(() => {
    setComposeCustomOpen(false);
    setComposeEnginePanelExpanded(false);
    setPendingStackNameFill(null);
    setComposeCustomUrl('');
    setComposeCustomSha256('');
    composeLoadSeqRef.current += 1;
    setComposeDraft(createEmptyComposeDraft());
    setPendingComposeSwitch(null);
  }, [setComposeCustomOpen, setComposeDraft]);

  const nextComposeEnvRowId = () => {
    composeEnvRowSeqRef.current += 1;
    return `env-${composeEnvRowSeqRef.current}`;
  };

  const loadComposeStackDetail = async (
    stackName: string,
    opts?: { switchTab?: boolean; skipDirtyGuard?: boolean },
  ) => {
    const cleaned = stackName.trim().toLowerCase();
    if (!cleaned) {
      return;
    }
    if (!opts?.skipDirtyGuard && isComposeDraftDirty(composeDraft)) {
      setPendingComposeSwitch({
        kind: 'load',
        stackName: cleaned,
        switchTab: Boolean(opts?.switchTab),
      });
      return;
    }
    if (opts?.switchTab) {
      setActiveTab('compose');
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`读取 Compose 编排栈 ${cleaned}`));
      return;
    }
    const reqSeq = ++composeLoadSeqRef.current;
    setComposeStackLoading(true);
    try {
      const res = await workbenchApiGet<Record<string, unknown>>(
        ctx,
        `/api/compose/stack?name=${encodeURIComponent(cleaned)}`,
      );
      if (reqSeq !== composeLoadSeqRef.current) {
        return;
      }
      if (!res.ok || !res.data) {
        const errCode =
          res.data && typeof res.data.errorCode === 'string' ? res.data.errorCode : '';
        if (errCode === 'COMPOSE_STACK_NOT_FOUND') {
          setComposeDraft(createEmptyComposeDraft(cleaned));
          setStatusNotice(
            `编排栈「${cleaned}」尚未由本控制台纳管；已初始化空白草稿，请粘贴其 docker-compose.yml 后部署接管`,
          );
          return;
        }
        setStatusNotice(res.error || `读取 Compose 编排栈 ${cleaned} 失败`);
        return;
      }
      const detail = normalizeDockerComposeStackDetail(res.data);
      if (!detail) {
        setStatusNotice(`解析 Compose 编排栈 ${cleaned} 详情失败`);
        return;
      }
      setComposeDraft(createComposeDraftFromDetail(detail, false, nextComposeEnvRowId));
      setStatusNotice(`已加载 Compose 编排栈：${detail.stack.name}`);
    } finally {
      if (reqSeq === composeLoadSeqRef.current) {
        setComposeStackLoading(false);
      }
    }
  };

  const handleNewComposeStack = (opts?: { skipDirtyGuard?: boolean }) => {
    if (!opts?.skipDirtyGuard && isComposeDraftDirty(composeDraft)) {
      setPendingComposeSwitch({ kind: 'new' });
      return;
    }
    composeLoadSeqRef.current += 1;
    setComposeDraft(createEmptyComposeDraft(''));
    setStatusNotice('已切换为新建 Compose 编排栈');
  };

  const handleConfirmPendingComposeSwitch = () => {
    const action = pendingComposeSwitch;
    setPendingComposeSwitch(null);
    if (!action) {
      return;
    }
    if (action.kind === 'new') {
      handleNewComposeStack({ skipDirtyGuard: true });
      return;
    }
    void loadComposeStackDetail(action.stackName, {
      switchTab: action.switchTab,
      skipDirtyGuard: true,
    });
  };

  const applyComposeStackNameFill = useCallback(
    (stackName: string) => {
      setComposeDraft((prev) => updateComposeDraftStackName(prev, stackName));
      setStatusNotice(
        `已仅填入编排栈名「${stackName}」（当前 YAML 与草稿内容未变动，不会自动读取已有配置）`,
      );
      if (typeof document !== 'undefined') {
        const inputEl = document.getElementById('docker-compose-stack-name-input');
        if (inputEl instanceof HTMLInputElement) {
          inputEl.focus();
          inputEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
      }
    },
    [setComposeDraft, setStatusNotice],
  );

  const handleRequestComposeStackNameFill = useCallback(
    (stackName: string) => {
      if (shouldConfirmComposeStackNameSwitch(composeStackName, stackName, composeYaml)) {
        setPendingStackNameFill(stackName);
        return;
      }
      applyComposeStackNameFill(stackName);
    },
    [applyComposeStackNameFill, composeStackName, composeYaml],
  );

  const handleAddComposeEnvRow = () => {
    const rowId = nextComposeEnvRowId();
    setComposeDraft((prev) => addComposeDraftEnvRow(prev, rowId));
  };

  const handleUpdateComposeEnvRow = (
    rowId: string,
    field: 'key' | 'value',
    nextVal: string,
  ) => {
    setComposeDraft((prev) => updateComposeDraftEnvRow(prev, rowId, field, nextVal));
  };

  const handleRemoveComposeEnvRow = (rowId: string) => {
    setComposeDraft((prev) => removeComposeDraftEnvRow(prev, rowId));
  };

  const handleToggleComposeEnvReveal = async () => {
    const nextReveal = !composeDraft.envRevealed;
    const targetStack = composeDraft.selectedStack;
    if (!targetStack) {
      setComposeDraft((prev) => applyComposeEnvRevealUpdate(prev, null, nextReveal));
      return;
    }
    if (!nextReveal) {
      setComposeDraft((prev) => applyComposeEnvRevealUpdate(prev, null, false));
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`读取 Compose 编排栈 ${targetStack} 密钥`));
      return;
    }
    const reqSeq = ++composeLoadSeqRef.current;
    setComposeStackLoading(true);
    try {
      const res = await workbenchApiGet<Record<string, unknown>>(
        ctx,
        `/api/compose/stack?name=${encodeURIComponent(targetStack)}&reveal=1`,
      );
      if (reqSeq !== composeLoadSeqRef.current) {
        return;
      }
      if (!res.ok || !res.data) {
        setStatusNotice(res.error || `读取 Compose 编排栈 ${targetStack} 密钥失败`);
        return;
      }
      const detail = normalizeDockerComposeStackDetail(res.data);
      if (!detail) {
        setStatusNotice(`解析 Compose 编排栈 ${targetStack} 密钥失败`);
        return;
      }
      setComposeDraft((prev) => {
        if (prev.selectedStack !== targetStack) {
          return prev;
        }
        return applyComposeEnvRevealUpdate(prev, detail.env, true);
      });
    } finally {
      if (reqSeq === composeLoadSeqRef.current) {
        setComposeStackLoading(false);
      }
    }
  };

  const handleComposeStackAction = async (
    stackName: string,
    action: 'start' | 'stop' | 'restart',
  ) => {
    const labelMap: Record<'start' | 'stop' | 'restart', string> = {
      start: '启动',
      stop: '停止',
      restart: '重启',
    };
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`${labelMap[action]} Compose 编排栈 ${stackName}`));
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在${labelMap[action]} Compose 栈 ${stackName}…`);
    try {
      const res = await workbenchApiPost<Record<string, unknown>>(ctx, '/api/compose/action', {
        stackName,
        action,
      });
      if (!res.ok) {
        setStatusNotice(res.error || `${labelMap[action]} Compose 栈 ${stackName} 失败`);
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        return;
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已${labelMap[action]} Compose 编排栈：${stackName}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleRedeployComposeStack = async (stackName: string) => {
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`重新部署 Compose 编排栈 ${stackName}`));
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在读取已保存配置并重新部署 Compose 栈 ${stackName}…`);
    let delegated = false;
    try {
      const res = await workbenchApiGet<Record<string, unknown>>(
        ctx,
        `/api/compose/stack?name=${encodeURIComponent(stackName)}`,
      );
      const detail = res.ok ? normalizeDockerComposeStackDetail(res.data) : null;
      if (!res.ok || !detail || !detail.yaml.trim()) {
        setStatusNotice(res.error || `无法读取已保存的 Compose 配置：${stackName}`);
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        return;
      }
      const savedEnv = detail.env.map((entry) => ({
        key: entry.key,
        value: entry.value,
        ...(entry.masked ? { keepExisting: true } : {}),
      }));
      delegated = true;
      await handleDeployCompose({
        stackNameOverride: stackName,
        yamlOverride: detail.yaml,
        envOverride: savedEnv,
      });
    } finally {
      if (!delegated) {
        setMutationBusy(false);
      }
    }
  };

  const handlePullComposeStack = async (
    stackName: string,
    opts?: { confirmHostPrivilege?: boolean },
  ) => {
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`拉取并更新 Compose 编排栈 ${stackName}`));
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在拉取镜像并更新 Compose 栈 ${stackName}…`);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
        }
      >(ctx, '/api/compose/pull', {
        stackName,
        confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        const confirmPayload = parseHostPrivilegeConfirmPayload(res.data, 'compose_pull');
        if (confirmPayload && !opts?.confirmHostPrivilege) {
          setHostPrivConfirm({
            payload: confirmPayload,
            stackName,
          });
          setStatusNotice('检测到高权限 Compose 能力，请核对风险弹窗并确认后拉取更新');
          return;
        }
        setStatusNotice(res.error || `拉取更新 Compose 栈 ${stackName} 失败`);
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          pendingOpContextRef.current.set(acceptedOp.operationId, {
            kind: 'compose_pull',
            stackName,
            confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
          });
          recordIncomingOperation(acceptedOp);
        }
        setStatusNotice(`已转入后台拉取并更新 Compose 栈：${stackName}`);
        return;
      }
      scheduleNotificationRefresh();
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已完成 Compose 编排栈拉取与更新：${stackName}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleConfirmComposeDown = async () => {
    const target = composeDownTarget;
    if (!target) {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`清理 Compose 编排栈 ${target.name}`));
      return;
    }
    const removeConfig = composeDownRemoveConfig;
    setMutationBusy(true);
    setStatusNotice(`正在停止并清理 Compose 栈 ${target.name}…`);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
        }
      >(ctx, '/api/compose/down', {
        stackName: target.name,
        removeConfig,
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        }
        setStatusNotice(res.error || `清理 Compose 栈 ${target.name} 失败`);
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        return;
      }
      setComposeDownTarget(null);
      setComposeDownRemoveConfig(false);
      if (removeConfig && selectedComposeStack === target.name) {
        composeLoadSeqRef.current += 1;
        setComposeDraft(createEmptyComposeDraft(''));
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          pendingOpContextRef.current.set(acceptedOp.operationId, {
            kind: 'compose_down',
            stackName: target.name,
          });
          recordIncomingOperation(acceptedOp);
        }
        setStatusNotice(`已转入后台清理 Compose 栈：${target.name}`);
        return;
      }
      scheduleNotificationRefresh();
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(
        removeConfig
          ? `已停止并移除 Compose 编排栈及配置：${target.name}（数据卷已保留）`
          : `已停止并清理 Compose 编排栈容器与网络：${target.name}（配置与数据卷已保留）`,
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const handleDeployCompose = async (
    opts?: {
      confirmHostPrivilege?: boolean;
      stackNameOverride?: string;
      yamlOverride?: string;
      envOverride?: Array<{ key: string; value: string; keepExisting?: boolean }>;
      submittedDraftOverride?: ComposeSubmittedDraftSnapshot;
    },
  ) => {
    const targetYaml = opts?.yamlOverride ?? composeYaml;
    const resolvedStack = normalizeComposeStackName(
      opts?.stackNameOverride ?? resolveComposeStackName(composeStackName, targetYaml),
    );
    const stackCheck = validateComposeStackName(resolvedStack);
    const yamlCheck = validateComposeYaml(targetYaml);
    setComposeStackError(stackCheck.valid ? null : stackCheck.message);
    setComposeYamlError(yamlCheck.valid ? null : yamlCheck.message);
    if (!stackCheck.valid || !yamlCheck.valid) {
      return;
    }
    const targetEnv = opts?.envOverride ?? buildComposeEnvPayload(composeEnvRows);
    const isEditorDraftDeploy =
      opts?.stackNameOverride === undefined &&
      opts?.yamlOverride === undefined &&
      opts?.envOverride === undefined;
    const submittedDraft: ComposeSubmittedDraftSnapshot | null =
      opts?.submittedDraftOverride ??
      (isEditorDraftDeploy
        ? createComposeSubmittedDraftSnapshot(composeDraft, resolvedStack)
        : null);
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatBackendUnavailableMessage(`验证并部署 Compose 编排栈 ${resolvedStack || ''}`),
      );
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在校验并部署 Compose 栈 ${resolvedStack}…`);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
        }
      >(ctx, '/api/compose/up', {
        stackName: resolvedStack,
        yaml: targetYaml,
        env: targetEnv,
        confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        const confirmPayload = parseHostPrivilegeConfirmPayload(res.data, 'compose_up');
        if (confirmPayload && !opts?.confirmHostPrivilege) {
          setHostPrivConfirm({
            payload: confirmPayload,
            stackName: resolvedStack,
            yaml: targetYaml,
            envPayload: targetEnv,
            submittedDraft: submittedDraft ?? undefined,
          });
          setStatusNotice('检测到高权限 Compose 能力，请核对风险弹窗并确认后执行');
          return;
        }
        setStatusNotice(res.error || 'Compose 校验或部署失败');
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          pendingOpContextRef.current.set(acceptedOp.operationId, {
            kind: 'compose_up',
            stackName: resolvedStack,
            yaml: targetYaml,
            envPayload: targetEnv,
            submittedDraft: submittedDraft ?? undefined,
            confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
          });
          recordIncomingOperation(acceptedOp);
        }
        setStatusNotice(`已转入后台部署 Compose 栈：${resolvedStack}`);
        return;
      }
      if (submittedDraft) {
        setComposeDraft((prev) => reconcileComposeDraftAfterDeploy(prev, submittedDraft));
      }
      scheduleNotificationRefresh();
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已验证并部署 Compose 编排栈：${resolvedStack}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleInstallComposeEngine = async (
    sourceMode: 'official' | 'custom',
    opts?: {
      confirmHostPrivilege?: boolean;
      urlOverride?: string;
      shaOverride?: string;
      confirmedShaOverride?: string;
    },
  ) => {
    const defaultVer = composeEngine?.defaultRelease.version || 'v2.40.3';
    const actionLabel =
      sourceMode === 'official'
        ? `安装官方受管 Compose 引擎 (${defaultVer})`
        : '从自定义 HTTPS 镜像源安装受管 Compose 引擎';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(actionLabel));
      return;
    }
    const trimmedUrl = (opts?.urlOverride ?? composeCustomUrl).trim();
    const trimmedSha = (opts?.shaOverride ?? composeCustomSha256).trim();
    const trimmedConfirmedSha = (opts?.confirmedShaOverride ?? '').trim();
    if (sourceMode === 'custom' && !trimmedUrl.toLowerCase().startsWith('https://')) {
      setStatusNotice('自定义下载源必须以 https:// 开头');
      return;
    }
    const maybeOpenConfirmModal = (rawPayload: unknown): boolean => {
      const confirmPayload = parseHostPrivilegeConfirmPayload(rawPayload, 'compose_engine_install');
      if (!confirmPayload || sourceMode !== 'custom') {
        return false;
      }
      setHostPrivConfirm({
        payload: confirmPayload,
        customUrl: trimmedUrl,
        customSha256: trimmedSha,
      });
      setStatusNotice(
        opts?.confirmHostPrivilege
          ? '重新下载的自定义 Compose 二进制摘要与此前确认值不一致，请核对最新摘要后重新确认'
          : '自定义 Compose 二进制不属于官方可信摘要，请核对弹窗详情并确认后继续',
      );
      return true;
    };
    setMutationBusy(true);
    setStatusNotice(
      sourceMode === 'official'
        ? `正在请求自动选源安装 Compose ${defaultVer}…`
        : '正在请求从指定 HTTPS 地址安装 Compose…',
    );
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
          composeEngine?: unknown;
        }
      >(ctx, '/api/compose/engine/install', {
        sourceMode,
        url: sourceMode === 'custom' ? trimmedUrl : '',
        sha256: sourceMode === 'custom' ? trimmedSha : '',
        confirmedSha256: sourceMode === 'custom' ? trimmedConfirmedSha : '',
        confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        if (maybeOpenConfirmModal(res.data)) {
          return;
        }
        setStatusNotice(res.error || '受管 Compose 引擎安装失败');
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          pendingOpContextRef.current.set(acceptedOp.operationId, {
            kind: 'compose_engine_install',
            customUrl: trimmedUrl,
            customSha256: trimmedSha,
            confirmedSha256: trimmedConfirmedSha,
            confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
          });
          recordIncomingOperation(acceptedOp);
        }
        setStatusNotice(
          sourceMode === 'official'
            ? `受管 Compose (${defaultVer}) 安装已转入后台执行，可随时查看进度`
            : '自定义 Compose 引擎安装已转入后台执行，可随时查看进度',
        );
        return;
      } else {
        const nextEng = res.data.composeEngine
          ? normalizeDockerComposeEnginePayload(res.data.composeEngine)
          : null;
        if (nextEng) {
          composeEngineRevisionRef.current += 1;
          setComposeEngine(nextEng);
        } else {
          await fetchLiveComposeEngine({ clearNoticeOnSuccess: false });
        }
      }
      scheduleNotificationRefresh();
      setComposeCustomOpen(false);
      setStatusNotice(
        sourceMode === 'official'
          ? `已完成受管 Compose 引擎 (${defaultVer}) 在线安装与校验`
          : '已从自定义 HTTPS 镜像源完成受管 Compose 引擎安装与摘要核验',
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const handleConfirmHostPrivilegeSubmit = async () => {
    const current = hostPrivConfirm;
    if (!current) {
      return;
    }
    setHostPrivConfirm(null);
    if (current.payload.actionKind === 'compose_engine_install') {
      const isRecorded = current.payload.digestTrustSource === 'host_privileged_recorded_sha256';
      await handleInstallComposeEngine('custom', {
        confirmHostPrivilege: true,
        urlOverride: current.customUrl || current.payload.url,
        shaOverride: isRecorded ? '' : (current.customSha256 || current.payload.requestedSha256 || ''),
        confirmedShaOverride: isRecorded ? (current.payload.actualSha256 || '') : '',
      });
      return;
    }
    if (current.payload.actionKind === 'compose_pull') {
      const targetStack = current.stackName ?? current.payload.stackName ?? '';
      if (targetStack) {
        await handlePullComposeStack(targetStack, { confirmHostPrivilege: true });
      }
      return;
    }
    await handleDeployCompose({
      confirmHostPrivilege: true,
      stackNameOverride: current.stackName ?? current.payload.stackName,
      yamlOverride: current.yaml,
      envOverride: current.envPayload,
      submittedDraftOverride: current.submittedDraft,
    });
  };

  const handleUninstallComposeEngine = async (): Promise<string | null> => {
    const actionLabel = '卸载受管 Compose 引擎';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      const errMsg = formatBackendUnavailableMessage(actionLabel);
      setStatusNotice(errMsg);
      return errMsg;
    }
    setMutationBusy(true);
    setStatusNotice('正在卸载受管 Compose 引擎二进制（既有编排栈与 YAML 将完整保留）…');
    try {
      const res = await workbenchApiPost<{ ok?: boolean; composeEngine?: unknown }>(
        ctx,
        '/api/compose/engine/uninstall',
        {},
      );
      if (!res.ok || !res.data) {
        const errMsg = res.error || '卸载受管 Compose 引擎失败';
        setStatusNotice(errMsg);
        return errMsg;
      }
      const nextEng = res.data.composeEngine
        ? normalizeDockerComposeEnginePayload(res.data.composeEngine)
        : null;
      if (nextEng) {
        composeEngineRevisionRef.current += 1;
        setComposeEngine(nextEng);
      } else {
        await fetchLiveComposeEngine({ clearNoticeOnSuccess: false });
      }
      setStatusNotice(`已卸载受管 Compose 引擎（所有 Compose 编排栈与 YAML 定义均已保留）`);
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  return {
    composeStackLoading,
    pendingComposeSwitch,
    setPendingComposeSwitch,
    composeDownTarget,
    setComposeDownTarget,
    composeDownRemoveConfig,
    setComposeDownRemoveConfig,
    selectedComposeStack,
    composeStackName,
    composeYaml,
    composeEnvRows,
    composeEnvRevealed,
    composeStackHasSourceYaml,
    composeStackPendingCandidate,
    composeDraftDirty,
    composeEnginePanelExpanded,
    setComposeEnginePanelExpanded,
    pendingStackNameFill,
    setPendingStackNameFill,
    composeCustomUrl,
    setComposeCustomUrl,
    composeCustomSha256,
    setComposeCustomSha256,
    composeStackError,
    setComposeStackError,
    composeYamlError,
    setComposeYamlError,
    resetComposeWorkflowState,
    loadComposeStackDetail,
    handleNewComposeStack,
    handleConfirmPendingComposeSwitch,
    applyComposeStackNameFill,
    handleRequestComposeStackNameFill,
    handleAddComposeEnvRow,
    handleUpdateComposeEnvRow,
    handleRemoveComposeEnvRow,
    handleToggleComposeEnvReveal,
    handleComposeStackAction,
    handleRedeployComposeStack,
    handlePullComposeStack,
    handleConfirmComposeDown,
    handleDeployCompose,
    handleInstallComposeEngine,
    handleConfirmHostPrivilegeSubmit,
    handleUninstallComposeEngine,
  };
}
