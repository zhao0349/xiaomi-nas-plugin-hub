import React, { useEffect, useRef, useState } from 'react';
import { triggerBrowserBlobDownload } from '../../lib/nasDownload';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../lib/workbenchClient';
import {
  formatBackendUnavailableMessage,
  normalizeDockerOverviewPayload,
  parseHostPrivilegeConfirmPayload,
  type DockerContainerItem,
  type DockerHostPrivilegeConfirmPayload,
  type DockerRestartPolicy,
} from '../../lib/pluginWorkbenches';
import {
  createDockerWizardFileImportController,
  formatDockerCpuLimit,
  formatDockerMemoryLimit,
  normalizeDockerContainerConfigSpec,
  validateDockerResourceLimitInput,
  validateDockerWizardBasicStep,
  type DockerContainerConfigSpec,
  type DockerContainerWizardMode,
} from '../../lib/dockerStandalone';

export interface WizardPortRow {
  id: string;
  hostIp: string;
  hostPort: string;
  containerPort: string;
  protocol: 'tcp' | 'udp';
}

export interface WizardMountRow {
  id: string;
  type: 'bind' | 'volume';
  source: string;
  target: string;
  readOnly: boolean;
}

export interface WizardEnvRow {
  id: string;
  key: string;
  value: string;
}

export type DockerWizardStep = 'basic' | 'network' | 'storage';

interface UseDockerStandaloneWizardArgs {
  setContainers: React.Dispatch<React.SetStateAction<DockerContainerItem[]>>;
  setMutationBusy: React.Dispatch<React.SetStateAction<boolean>>;
  setStatusNotice: (msg: string | null) => void;
  setActiveTabToContainers: () => void;
  fetchLiveOverview: (options?: { clearNoticeOnSuccess?: boolean }) => Promise<boolean | void>;
  onRequireHostPrivilegeConfirm: (
    payload: DockerHostPrivilegeConfirmPayload,
    onConfirmContainer: () => Promise<void>,
  ) => void;
}

export function useDockerStandaloneWizard({
  setContainers,
  setMutationBusy,
  setStatusNotice,
  setActiveTabToContainers,
  fetchLiveOverview,
  onRequireHostPrivilegeConfirm,
}: UseDockerStandaloneWizardArgs) {
  const [limitEditorContainerId, setLimitEditorContainerId] = useState<string | null>(null);
  const [limitCpuInput, setLimitCpuInput] = useState('');
  const [limitMemMibInput, setLimitMemMibInput] = useState('');
  const [limitEditorError, setLimitEditorError] = useState<string | null>(null);
  const [limitEditorSaving, setLimitEditorSaving] = useState(false);

  const [wizardOpen, setWizardOpen] = useState(false);
  const [wizardMode, setWizardMode] = useState<DockerContainerWizardMode>('create');
  const [wizardStep, setWizardStep] = useState<DockerWizardStep>('basic');
  const [wizardTargetId, setWizardTargetId] = useState('');
  const [wizardName, setWizardName] = useState('');
  const [wizardImage, setWizardImage] = useState('');
  const [wizardRestartPolicy, setWizardRestartPolicy] = useState<DockerRestartPolicy>('unless-stopped');
  const [wizardStartImmediately, setWizardStartImmediately] = useState(true);
  const [wizardCpuInput, setWizardCpuInput] = useState('');
  const [wizardMemMibInput, setWizardMemMibInput] = useState('');
  const [wizardNetwork, setWizardNetwork] = useState('bridge');
  const [wizardPorts, setWizardPorts] = useState<WizardPortRow[]>([]);
  const [wizardMounts, setWizardMounts] = useState<WizardMountRow[]>([]);
  const [wizardEnv, setWizardEnv] = useState<WizardEnvRow[]>([]);
  const [wizardPrivileged, setWizardPrivileged] = useState(false);
  const [wizardDevicesText, setWizardDevicesText] = useState('');
  const [wizardImportOpen, setWizardImportOpen] = useState(false);
  const [wizardImportJsonText, setWizardImportJsonText] = useState('');
  const [wizardError, setWizardError] = useState<string | null>(null);
  const [wizardBusy, setWizardBusy] = useState(false);
  const wizardFileInputRef = useRef<HTMLInputElement | null>(null);
  const wizardImportControllerRef = useRef(createDockerWizardFileImportController());
  const wizardRowSeqRef = useRef(0);
  const nextWizardRowId = (prefix: string) => `${prefix}-${++wizardRowSeqRef.current}`;

  useEffect(() => {
    const controller = wizardImportControllerRef.current;
    return () => {
      controller.invalidateSession();
    };
  }, []);

  const applyConfigToWizardForm = (
    cfg: DockerContainerConfigSpec,
    options?: { overrideName?: string },
  ) => {
    setWizardName(options?.overrideName !== undefined ? options.overrideName : cfg.name);
    setWizardImage(cfg.image);
    setWizardRestartPolicy(cfg.restartPolicy);
    setWizardNetwork(cfg.network || 'bridge');
    setWizardCpuInput(cfg.cpuLimitCores > 0 ? String(cfg.cpuLimitCores) : '');
    setWizardMemMibInput(
      cfg.memoryLimitBytes > 0 ? String(Math.round(cfg.memoryLimitBytes / (1024 * 1024))) : '',
    );
    setWizardPorts(
      cfg.ports.map((p) => ({
        id: nextWizardRowId('port'),
        hostIp: p.hostIp ?? '',
        hostPort: p.hostPort !== undefined ? String(p.hostPort) : '',
        containerPort: String(p.containerPort),
        protocol: p.protocol,
      })),
    );
    setWizardMounts(
      cfg.mounts.map((m) => ({
        id: nextWizardRowId('mnt'),
        type: m.type,
        source: m.source,
        target: m.target,
        readOnly: m.readOnly,
      })),
    );
    setWizardEnv(
      cfg.env.map((e) => ({
        id: nextWizardRowId('env'),
        key: e.key,
        value: e.value,
      })),
    );
    setWizardPrivileged(Boolean(cfg.privileged));
    setWizardDevicesText((cfg.devices ?? []).join('\n'));
  };

  const handleOpenCreateWizard = (options?: {
    image?: string;
    mode?: DockerContainerWizardMode;
    targetId?: string;
    config?: DockerContainerConfigSpec;
    overrideName?: string;
  }) => {
    wizardImportControllerRef.current.beginSession();
    const mode = options?.mode ?? 'create';
    setWizardMode(mode);
    setWizardStep('basic');
    setWizardTargetId(options?.targetId ?? '');
    setWizardError(null);
    setWizardImportOpen(false);
    setWizardImportJsonText('');
    setWizardStartImmediately(true);
    if (options?.config) {
      applyConfigToWizardForm(options.config, { overrideName: options.overrideName });
    } else {
      const rawImg = (options?.image ?? '').trim();
      const suggestedName = rawImg
        ? rawImg
            .split('/')
            .pop()
            ?.split(':')[0]
            ?.replace(/[^A-Za-z0-9_.-]/g, '-')
            .replace(/^[^A-Za-z0-9]+/, '') || ''
        : '';
      setWizardName(suggestedName);
      setWizardImage(rawImg);
      setWizardRestartPolicy('unless-stopped');
      setWizardCpuInput('');
      setWizardMemMibInput('');
      setWizardNetwork('bridge');
      setWizardPorts([]);
      setWizardMounts([]);
      setWizardEnv([]);
      setWizardPrivileged(false);
      setWizardDevicesText('');
    }
    setWizardOpen(true);
  };

  const fetchContainerConfigSpec = async (
    container: DockerContainerItem,
    actionLabel: string,
  ): Promise<DockerContainerConfigSpec | null> => {
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(actionLabel));
      return null;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiGet<{ ok?: boolean; config?: unknown }>(
        ctx,
        `/api/containers/config?id=${encodeURIComponent(container.id)}`,
      );
      if (!res.ok || !res.data) {
        setStatusNotice(res.error || `${actionLabel}失败`);
        return null;
      }
      const normalized = normalizeDockerContainerConfigSpec(res.data.config);
      if (!normalized) {
        setStatusNotice(`${actionLabel}失败：服务端返回的配置格式无效`);
        return null;
      }
      return normalized;
    } finally {
      setMutationBusy(false);
    }
  };

  const handleOpenEditContainer = async (container: DockerContainerItem) => {
    const cfg = await fetchContainerConfigSpec(container, `读取容器 ${container.name} 配置`);
    if (!cfg) return;
    handleOpenCreateWizard({ mode: 'edit', targetId: container.id, config: cfg });
  };

  const handleOpenDuplicateContainer = async (container: DockerContainerItem) => {
    const cfg = await fetchContainerConfigSpec(container, `复制容器 ${container.name} 配置`);
    if (!cfg) return;
    const baseName = (cfg.name || container.name).replace(/-copy(-\d+)?$/, '');
    handleOpenCreateWizard({ mode: 'duplicate', config: cfg, overrideName: `${baseName}-copy` });
  };

  const handleExportContainerJson = async (container: DockerContainerItem) => {
    const cfg = await fetchContainerConfigSpec(container, `导出容器 ${container.name} 配置`);
    if (!cfg) return;
    const jsonText = `${JSON.stringify(cfg, null, 2)}\n`;
    const blob = new Blob([jsonText], { type: 'application/json;charset=utf-8' });
    const safeName = container.name.replace(/[^A-Za-z0-9_.-]/g, '_');
    triggerBrowserBlobDownload(blob, `${safeName}-docker-config.json`);
    setStatusNotice(`已导出容器 ${container.name} 的 JSON 配置文件`);
  };

  const handleCloseWizard = () => {
    if (wizardBusy || wizardImportControllerRef.current.isBusy()) return;
    wizardImportControllerRef.current.invalidateSession();
    setWizardOpen(false);
  };

  const applyImportedWizardConfig = (config: DockerContainerConfigSpec) => {
    if (wizardImportControllerRef.current.isBusy()) return;
    applyConfigToWizardForm(config);
    setWizardStep('basic');
    setWizardError(null);
    setWizardImportOpen(false);
    setWizardImportJsonText('');
    setStatusNotice(`已导入容器 JSON 配置（镜像：${config.image}），请核对后提交`);
  };

  const handleImportWizardJsonTextChange = (nextText: string) => {
    if (wizardBusy || wizardImportControllerRef.current.isBusy()) return;
    setWizardImportJsonText(nextText);
  };

  const handleImportWizardJsonText = (rawText: string) => {
    if (wizardBusy || wizardImportControllerRef.current.isBusy()) return;
    wizardImportControllerRef.current.importJsonText(rawText, {
      onSuccess: (config) => applyImportedWizardConfig(config),
      onError: (error) => setWizardError(error),
    });
  };

  const handleImportWizardJsonFile = (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file || wizardBusy || wizardImportControllerRef.current.isBusy()) return;
    wizardImportControllerRef.current.readFile(file, {
      onSuccess: (config) => applyImportedWizardConfig(config),
      onError: (error) => setWizardError(error),
    });
  };

  const handleSelectWizardStep = (nextStep: DockerWizardStep) => {
    if (wizardBusy || nextStep === wizardStep) return;
    if (wizardStep === 'basic' && nextStep !== 'basic') {
      const basicValidation = validateDockerWizardBasicStep({
        name: wizardName,
        image: wizardImage,
        cpuInput: wizardCpuInput,
        memoryMibInput: wizardMemMibInput,
      });
      if (!basicValidation.ok) {
        setWizardError(basicValidation.error);
        return;
      }
      setWizardError(null);
    }
    setWizardStep(nextStep);
  };

  const handleWizardNextStep = () => {
    handleSelectWizardStep(wizardStep === 'basic' ? 'network' : 'storage');
  };

  const handleSubmitContainerWizard = async (confirmHostPrivilege = false) => {
    if (wizardBusy || wizardImportControllerRef.current.isBusy()) return;
    wizardImportControllerRef.current.cancelPendingRead();
    const basicValidation = validateDockerWizardBasicStep({
      name: wizardName,
      image: wizardImage,
      cpuInput: wizardCpuInput,
      memoryMibInput: wizardMemMibInput,
    });
    if (!basicValidation.ok) {
      setWizardStep('basic');
      setWizardError(basicValidation.error);
      return;
    }
    const { trimmedName, trimmedImage, cpuLimitCores, memoryLimitBytes } = basicValidation;

    const portsPayload: Array<{
      hostIp?: string;
      hostPort?: number;
      containerPort: number;
      protocol: 'tcp' | 'udp';
    }> = [];
    for (const row of wizardPorts) {
      const cTrim = row.containerPort.trim();
      const hTrim = row.hostPort.trim();
      if (!cTrim && !hTrim) continue;
      const cPort = Number(cTrim);
      if (!Number.isInteger(cPort) || cPort < 1 || cPort > 65535) {
        setWizardStep('network');
        setWizardError('容器端口必须为 1–65535 之间的整数');
        return;
      }
      const entry: {
        hostIp?: string;
        hostPort?: number;
        containerPort: number;
        protocol: 'tcp' | 'udp';
      } = { containerPort: cPort, protocol: row.protocol };
      if (hTrim) {
        const hPort = Number(hTrim);
        if (!Number.isInteger(hPort) || hPort < 1 || hPort > 65535) {
          setWizardStep('network');
          setWizardError('宿主机端口必须为 1–65535 之间的整数或留空');
          return;
        }
        entry.hostPort = hPort;
      }
      if (row.hostIp.trim()) {
        entry.hostIp = row.hostIp.trim();
      }
      portsPayload.push(entry);
    }

    const mountsPayload: Array<{
      type: 'bind' | 'volume';
      source: string;
      target: string;
      readOnly: boolean;
    }> = [];
    for (const row of wizardMounts) {
      const src = row.source.trim();
      const tgt = row.target.trim();
      if (!src && !tgt) continue;
      if (!src || !tgt) {
        setWizardStep('storage');
        setWizardError('挂载条目的来源与容器内路径均不能为空');
        return;
      }
      mountsPayload.push({ type: row.type, source: src, target: tgt, readOnly: row.readOnly });
    }

    const envPayload: Array<{ key: string; value: string }> = [];
    for (const row of wizardEnv) {
      const k = row.key.trim();
      if (!k && !row.value) continue;
      if (!k) {
        setWizardStep('storage');
        setWizardError('环境变量名称不能为空');
        return;
      }
      envPayload.push({ key: k, value: row.value });
    }

    const devicesPayload = wizardDevicesText
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean);

    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    const isEdit = wizardMode === 'edit';
    const actionLabel = isEdit ? `编辑重建容器 ${trimmedName}` : `创建容器 ${trimmedName}`;
    if (!ctx) {
      setWizardError(formatBackendUnavailableMessage(actionLabel));
      return;
    }

    const endpoint = isEdit ? '/api/containers/recreate' : '/api/containers/create';
    const payload: Record<string, unknown> = {
      ...(isEdit ? { id: wizardTargetId } : { start: wizardStartImmediately }),
      name: trimmedName,
      image: trimmedImage,
      restartPolicy: wizardRestartPolicy,
      network: wizardNetwork.trim() || 'bridge',
      ports: portsPayload,
      mounts: mountsPayload,
      env: envPayload,
      cpuLimitCores,
      memoryLimitBytes,
      privileged: wizardPrivileged,
      devices: devicesPayload,
      ...(confirmHostPrivilege ? { confirmHostPrivilege: true } : {}),
    };

    wizardImportControllerRef.current.setBusy(true);
    setWizardBusy(true);
    setMutationBusy(true);
    setWizardError(null);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        containers?: unknown[];
        healthVerificationSummary?: string;
        started?: boolean;
      }>(ctx, endpoint, payload);
      if (!res.ok || !res.data) {
        const hpChallenge = parseHostPrivilegeConfirmPayload(
          res.data,
          isEdit ? 'container_recreate' : 'container_create',
        );
        if (hpChallenge) {
          onRequireHostPrivilegeConfirm(hpChallenge, async () => {
            await handleSubmitContainerWizard(true);
          });
          return;
        }
        setWizardError(res.error || `${actionLabel}失败`);
        return;
      }
      if (Array.isArray(res.data.containers)) {
        const normalized = normalizeDockerOverviewPayload({ containers: res.data.containers });
        if (normalized) {
          setContainers(normalized.containers);
        }
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
      }
      wizardImportControllerRef.current.invalidateSession();
      setWizardOpen(false);
      setActiveTabToContainers();
      setStatusNotice(
        isEdit
          ? res.data.healthVerificationSummary || `容器 ${trimmedName} 已按新配置编辑重建完成`
          : res.data.started
            ? `已创建并启动单容器：${trimmedName}`
            : `已创建单容器（未启动）：${trimmedName}`,
      );
    } finally {
      wizardImportControllerRef.current.setBusy(false);
      setWizardBusy(false);
      setMutationBusy(false);
    }
  };

  const handleOpenResourceLimitEditor = (container: DockerContainerItem) => {
    if (limitEditorContainerId === container.id) {
      setLimitEditorContainerId(null);
      setLimitEditorError(null);
      return;
    }
    setLimitEditorContainerId(container.id);
    setLimitCpuInput(container.cpuLimitCores && container.cpuLimitCores > 0 ? String(container.cpuLimitCores) : '');
    setLimitMemMibInput(
      container.memoryLimitBytes && container.memoryLimitBytes > 0
        ? String(Math.round(container.memoryLimitBytes / (1024 * 1024)))
        : '',
    );
    setLimitEditorError(null);
  };

  const handleSaveResourceLimits = async (container: DockerContainerItem) => {
    const validated = validateDockerResourceLimitInput(limitCpuInput, limitMemMibInput);
    if (!validated.ok) {
      setLimitEditorError(validated.error);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setLimitEditorError(formatBackendUnavailableMessage(`更新容器 ${container.name} 资源限制`));
      return;
    }
    setLimitEditorSaving(true);
    setLimitEditorError(null);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        cpuLimitCores?: number;
        memoryLimitBytes?: number;
        containers?: unknown[];
      }>(ctx, '/api/containers/resources', {
        id: container.id,
        cpuLimitCores: validated.cpuLimitCores,
        memoryLimitBytes: validated.memoryLimitBytes,
      });
      if (!res.ok || !res.data) {
        setLimitEditorError(res.error || '更新容器资源限制失败');
        return;
      }
      if (Array.isArray(res.data.containers)) {
        const normalized = normalizeDockerOverviewPayload({ containers: res.data.containers });
        if (normalized) {
          setContainers(normalized.containers);
        }
      } else {
        setContainers((prev) =>
          prev.map((c) =>
            c.id === container.id
              ? {
                  ...c,
                  cpuLimitCores: validated.cpuLimitCores,
                  memoryLimitBytes: validated.memoryLimitBytes,
                }
              : c,
          ),
        );
      }
      setLimitEditorContainerId(null);
      setStatusNotice(
        `已实时更新容器 ${container.name} 资源限制（CPU：${formatDockerCpuLimit(
          validated.cpuLimitCores,
        )}，内存：${formatDockerMemoryLimit(validated.memoryLimitBytes)}），无需重启容器`,
      );
    } finally {
      setLimitEditorSaving(false);
    }
  };

  return {
    limitEditorContainerId,
    limitCpuInput,
    limitMemMibInput,
    limitEditorError,
    limitEditorSaving,
    setLimitCpuInput,
    setLimitMemMibInput,
    closeLimitEditor: () => {
      setLimitEditorContainerId(null);
      setLimitEditorError(null);
    },
    handleOpenResourceLimitEditor,
    handleSaveResourceLimits,
    wizardOpen,
    wizardMode,
    wizardStep,
    setWizardStep,
    wizardTargetId,
    wizardName,
    setWizardName,
    wizardImage,
    setWizardImage,
    wizardRestartPolicy,
    setWizardRestartPolicy,
    wizardStartImmediately,
    setWizardStartImmediately,
    wizardCpuInput,
    setWizardCpuInput,
    wizardMemMibInput,
    setWizardMemMibInput,
    wizardNetwork,
    setWizardNetwork,
    wizardPorts,
    setWizardPorts,
    wizardMounts,
    setWizardMounts,
    wizardEnv,
    setWizardEnv,
    wizardImportOpen,
    setWizardImportOpen,
    wizardImportJsonText,
    wizardError,
    wizardBusy,
    wizardFileInputRef,
    nextWizardRowId,
    handleOpenCreateWizard,
    handleOpenEditContainer,
    handleOpenDuplicateContainer,
    handleExportContainerJson,
    handleCloseWizard,
    handleImportWizardJsonTextChange,
    handleImportWizardJsonText,
    handleImportWizardJsonFile,
    handleSelectWizardStep,
    handleWizardNextStep,
    handleSubmitContainerWizard,
  };
}
