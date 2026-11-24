import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { useModalKeyboardFocus } from '../components/useModalKeyboardFocus';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';
import {
  DOCKER_IMAGE_SORT_OPTIONS,
  DOCKER_RESTART_POLICY_OPTIONS,
  type DockerContainerItem,
  type DockerImageItem,
  type DockerImageSortOrder,
  type DockerRestartPolicy,
  formatWorkbenchMutationFeedback,
  isProtectedDockerContainer,
  normalizeDockerComposeEnginePayload,
  normalizeDockerOverviewPayload,
  resolveDockerContainersEmptyState,
  sortDockerImages,
  type DockerComposeEngineStatus,
  type DockerComposeStackItem,
  type DockerUnconfirmedComposeDeploymentItem,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';

export interface DockerLiveSnapshotSeed {
  containers: DockerContainerItem[];
  images?: DockerImageItem[];
  composeStacks?: DockerComposeStackItem[];
  unconfirmedComposeDeployments?: DockerUnconfirmedComposeDeploymentItem[];
  composeEngine?: DockerComposeEngineStatus | null;
}

export interface DockerWorkbenchProps {
  executionMode?: WorkbenchExecutionMode;
  initialLiveSnapshot?: DockerLiveSnapshotSeed | null;
}

const SEED_CONTAINERS: DockerContainerItem[] = [
  {
    id: 'c-miot-central',
    name: 'miot_central',
    image: 'registry.mi.com/nas/miot-central:2.4.1',
    state: 'running',
    statusText: '运行中 · 已持续 18 天',
    ports: '127.0.0.1:8123->8123/tcp',
    cpuPercent: 1.8,
    memoryText: '148 MB',
    restartPolicy: 'always',
    protectedSystem: true,
  },
  {
    id: 'c-jellyfin',
    name: 'jellyfin-hw',
    image: 'jellyfin/jellyfin:10.9.11',
    state: 'running',
    statusText: '运行中 · 已持续 6 天',
    ports: '0.0.0.0:8096->8096/tcp',
    cpuPercent: 14.2,
    memoryText: '920 MB',
    restartPolicy: 'unless-stopped',
  },
  {
    id: 'c-immich',
    name: 'immich-server',
    image: 'ghcr.io/immich-app/immich-server:release',
    state: 'running',
    statusText: '运行中 · 已持续 4 天',
    ports: '0.0.0.0:2283->3001/tcp',
    cpuPercent: 6.4,
    memoryText: '1.24 GB',
    restartPolicy: 'unless-stopped',
  },
  {
    id: 'c-watchtower',
    name: 'watchtower-once',
    image: 'containrrr/watchtower:latest',
    state: 'exited',
    statusText: '已停止 (Exit 0) · 9 小时前',
    ports: '无端口映射',
    cpuPercent: 0,
    memoryText: '0 MB',
    restartPolicy: 'no',
  },
];

const SEED_IMAGES: DockerImageItem[] = [
  {
    id: 'sha256:9f82a1',
    repository: 'ghcr.io/immich-app/immich-server',
    tag: 'release',
    sizeText: '1.38 GB',
    pulledAtMs: 1762600000000,
    createdAtMs: 1762100000000,
    pulledAtLabel: '2 小时前拉取',
    createdAtLabel: '2026-11-02 创建',
    inUse: true,
  },
  {
    id: 'sha256:7d31b8',
    repository: 'jellyfin/jellyfin',
    tag: '10.9.11',
    sizeText: '1.06 GB',
    pulledAtMs: 1762200000000,
    createdAtMs: 1762400000000,
    pulledAtLabel: '5 天前拉取',
    createdAtLabel: '2026-11-05 创建',
    inUse: true,
  },
  {
    id: 'sha256:3c09e4',
    repository: 'containrrr/watchtower',
    tag: 'latest',
    sizeText: '28.4 MB',
    pulledAtMs: 1761500000000,
    createdAtMs: 1761800000000,
    pulledAtLabel: '14 天前拉取',
    createdAtLabel: '2026-10-28 创建',
    inUse: false,
  },
];

const DEFAULT_COMPOSE_YAML = `name: media-stack
services:
  jellyfin:
    image: jellyfin/jellyfin:10.9.11
    container_name: jellyfin-hw
    restart: unless-stopped
    ports:
      - "8096:8096"
    volumes:
      - /nas/pool0/u10001/data/docker/jellyfin/config:/config
      - /nas/pool0/u10001/data/media:/media:ro
`;

export const DockerWorkbench: React.FC<DockerWorkbenchProps> = ({
  executionMode = 'live',
  initialLiveSnapshot = null,
}) => {
  const [activeTab, setActiveTab] = useState<'containers' | 'images' | 'compose' | 'volumes'>(
    'containers',
  );
  const [containers, setContainers] = useState<DockerContainerItem[]>(() => {
    if (executionMode === 'demo') {
      return SEED_CONTAINERS;
    }
    return initialLiveSnapshot ? initialLiveSnapshot.containers : [];
  });
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [imageSort, setImageSort] = useState<DockerImageSortOrder>('pulled_desc');
  const [images, setImages] = useState<DockerImageItem[]>(() => {
    if (executionMode === 'demo') {
      return SEED_IMAGES;
    }
    return initialLiveSnapshot?.images ?? [];
  });
  const [composeStacks, setComposeStacks] = useState<DockerComposeStackItem[]>(() => {
    if (executionMode === 'demo') {
      return [
        { name: 'media-stack', updatedAt: 0 },
        { name: 'home-automation', updatedAt: 0 },
      ];
    }
    return initialLiveSnapshot?.composeStacks ?? [];
  });
  const [unconfirmedComposeDeployments, setUnconfirmedComposeDeployments] = useState<
    DockerUnconfirmedComposeDeploymentItem[]
  >(() =>
    executionMode === 'demo' ? [] : (initialLiveSnapshot?.unconfirmedComposeDeployments ?? []),
  );
  const [composeEngine, setComposeEngine] = useState<DockerComposeEngineStatus | null>(() =>
    executionMode === 'demo' ? null : (initialLiveSnapshot?.composeEngine ?? null),
  );
  const [composeCustomOpen, setComposeCustomOpen] = useState(false);
  const [composeCustomUrl, setComposeCustomUrl] = useState('');
  const [composeCustomSha256, setComposeCustomSha256] = useState('');
  const [liveSnapshotLoaded, setLiveSnapshotLoaded] = useState<boolean>(() =>
    executionMode === 'live' && initialLiveSnapshot !== null,
  );
  const [pullInput, setPullInput] = useState('');
  const [composeModalOpen, setComposeModalOpen] = useState(false);
  const [composeStackName, setComposeStackName] = useState(() =>
    executionMode === 'demo' ? 'media-stack' : '',
  );
  const [composeYaml, setComposeYaml] = useState(() =>
    executionMode === 'demo' ? DEFAULT_COMPOSE_YAML : '',
  );
  const [logContainer, setLogContainer] = useState<DockerContainerItem | null>(null);
  const [liveLogsText, setLiveLogsText] = useState<string | null>(null);
  const [liveLogsLoading, setLiveLogsLoading] = useState<boolean>(false);
  const [statusNotice, setStatusNotice] = useState<string | null>(null);
  const [mutationBusy, setMutationBusy] = useState<boolean>(false);
  const [refreshingOverview, setRefreshingOverview] = useState<boolean>(false);

  const logsDialogRef = useRef<HTMLDivElement | null>(null);
  const composeDialogRef = useRef<HTMLDivElement | null>(null);

  const { restoreTriggerFocus: restoreLogsTriggerFocus } = useModalKeyboardFocus({
    layerId: 'docker-logs-modal',
    isOpen: logContainer !== null,
    dialogRef: logsDialogRef,
    triggerElementId: logContainer ? `docker-logs-btn-${logContainer.name}` : undefined,
    onCancel: () => setLogContainer(null),
  });

  const { restoreTriggerFocus: restoreComposeTriggerFocus } = useModalKeyboardFocus({
    layerId: 'docker-compose-modal',
    isOpen: composeModalOpen,
    dialogRef: composeDialogRef,
    triggerElementId: 'docker-open-compose-modal-btn',
    onCancel: () => setComposeModalOpen(false),
  });

  const handleCloseLogsModal = () => {
    setLogContainer(null);
    restoreLogsTriggerFocus();
  };

  const handleCloseComposeModal = () => {
    setComposeModalOpen(false);
    restoreComposeTriggerFocus();
  };

  useEffect(() => {
    setContainers(
      executionMode === 'demo'
        ? SEED_CONTAINERS
        : initialLiveSnapshot
          ? initialLiveSnapshot.containers
          : [],
    );
    setImages(
      executionMode === 'demo'
        ? SEED_IMAGES
        : (initialLiveSnapshot?.images ?? []),
    );
    setComposeStacks(
      executionMode === 'demo'
        ? [
            { name: 'media-stack', updatedAt: 0 },
            { name: 'home-automation', updatedAt: 0 },
          ]
        : (initialLiveSnapshot?.composeStacks ?? []),
    );
    setUnconfirmedComposeDeployments(
      executionMode === 'demo' ? [] : (initialLiveSnapshot?.unconfirmedComposeDeployments ?? []),
    );
    setComposeEngine(
      executionMode === 'demo' ? null : (initialLiveSnapshot?.composeEngine ?? null),
    );
    setComposeCustomOpen(false);
    setComposeCustomUrl('');
    setComposeCustomSha256('');
    setLiveSnapshotLoaded(executionMode === 'live' && initialLiveSnapshot !== null);
    setSelectedIds([]);
    setPullInput('');
    setComposeModalOpen(false);
    setComposeStackName(executionMode === 'demo' ? 'media-stack' : '');
    setComposeYaml(executionMode === 'demo' ? DEFAULT_COMPOSE_YAML : '');
    setLogContainer(null);
    setLiveLogsText(null);
    setLiveLogsLoading(false);
    setStatusNotice(null);
    setMutationBusy(false);
  }, [executionMode, initialLiveSnapshot]);

  const fetchLiveOverview = useCallback(
    async (opts?: { sortOrder?: DockerImageSortOrder; signal?: AbortSignal; clearNoticeOnSuccess?: boolean }) => {
      if (executionMode !== 'live' || typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (!ctx) {
        return false;
      }
      setRefreshingOverview(true);
      try {
        const sort = opts?.sortOrder ?? imageSort;
        const res = await workbenchApiGet<Record<string, unknown>>(
          ctx,
          `/api/overview?sort=${encodeURIComponent(sort)}`,
          { timeoutMs: 8000, signal: opts?.signal },
        );
        if (opts?.signal?.aborted) {
          return false;
        }
        if (!res.ok || !res.data) {
          setStatusNotice(
            res.timedOut
              ? '读取 Docker 实时状态超时，当前保持原状态等待重试'
              : res.error || `读取 Docker 实时状态失败 (${res.status || '异常'})`,
          );
          return false;
        }
        const normalized = normalizeDockerOverviewPayload(res.data);
        if (!normalized) {
          setStatusNotice('读取 Docker 实时状态返回格式异常');
          return false;
        }
        setLiveSnapshotLoaded(true);
        setContainers(normalized.containers);
        setImages(normalized.images);
        setComposeStacks(normalized.composeStacks);
        setUnconfirmedComposeDeployments(normalized.unconfirmedComposeDeployments);
        setComposeEngine(normalized.composeEngine);
        if (opts?.clearNoticeOnSuccess !== false) {
          setStatusNotice(null);
        }
        return true;
      } finally {
        if (!opts?.signal?.aborted) {
          setRefreshingOverview(false);
        }
      }
    },
    [executionMode, imageSort],
  );

  useEffect(() => {
    if (!logContainer || executionMode !== 'live') {
      setLiveLogsText(null);
      setLiveLogsLoading(false);
      return;
    }
    if (typeof window === 'undefined') {
      setLiveLogsText(
        '尚未连接到容器实时日志接口，无法读取真实日志（真实设备模式下不展示伪造日志）。',
      );
      setLiveLogsLoading(false);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setLiveLogsLoading(false);
      setLiveLogsText(
        '尚未连接到容器实时日志接口，无法读取真实日志（真实设备模式下不展示伪造日志）。',
      );
      return;
    }
    const controller = new AbortController();
    setLiveLogsLoading(true);
    setLiveLogsText(null);
    const logsPath = `/api/containers/logs?id=${encodeURIComponent(logContainer.id)}&tail=200`;
    void workbenchApiGet<{ ok?: boolean; logs?: string; error?: string }>(ctx, logsPath, {
      timeoutMs: 6000,
      signal: controller.signal,
    }).then((res) => {
      if (controller.signal.aborted) {
        return;
      }
      setLiveLogsLoading(false);
      if (!res.ok || !res.data) {
        setLiveLogsText(
          res.timedOut
            ? '读取容器实时日志超时（真实设备模式下不展示伪造日志）。'
            : res.error || '读取容器实时日志失败（真实设备模式下不展示伪造日志）。',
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
  }, [executionMode, logContainer]);

  // Probe live backend /api/overview in live mode when mounted under valid standalone/gateway route
  useEffect(() => {
    if (executionMode !== 'live' || typeof window === 'undefined') {
      return;
    }
    const controller = new AbortController();
    void fetchLiveOverview({ signal: controller.signal });
    return () => {
      controller.abort();
    };
  }, [executionMode, fetchLiveOverview]);

  const sortedImages = useMemo(
    () => sortDockerImages(images, imageSort),
    [images, imageSort],
  );

  const toggleSelectContainer = (id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id],
    );
  };

  const inferStackName = useCallback((): string => {
    const manual = composeStackName.trim().toLowerCase();
    if (manual) {
      return manual;
    }
    const nameMatch = composeYaml.match(/^name[ \t]*:[ \t]*['"]?([A-Za-z0-9][A-Za-z0-9_-]{1,63})['"]?[ \t]*(?:#.*)?\r?$/m);
    if (nameMatch) {
      return nameMatch[1].toLowerCase();
    }
    return '';
  }, [composeStackName, composeYaml]);

  const pollDockerOperation = useCallback(
    async (
      ctx: NonNullable<ReturnType<typeof resolveWorkbenchRuntimeContext>>,
      opId: string,
    ): Promise<{ ok: boolean; error?: string }> => {
      const deadline = Date.now() + 90_000;
      while (Date.now() < deadline) {
        await new Promise((resolve) => window.setTimeout(resolve, 750));
        const res = await workbenchApiGet<{
          ok?: boolean;
          operationStatus?: string;
          error?: string;
        }>(ctx, `/api/operations?id=${encodeURIComponent(opId)}`, { timeoutMs: 8000 });
        if (!res.ok || !res.data) {
          return { ok: false, error: res.error || '查询后台操作状态失败' };
        }
        if (res.data.operationStatus === 'succeeded') {
          return { ok: true };
        }
        if (res.data.operationStatus === 'failed') {
          return { ok: false, error: res.data.error || '后台执行失败' };
        }
      }
      return { ok: false, error: '后台操作耗时较长，请稍后点击「刷新状态」确认结果' };
    },
    [],
  );

  const handleRestartPolicyChange = async (id: string, nextPolicy: DockerRestartPolicy) => {
    const target = containers.find((c) => c.id === id);
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `更新容器「${target?.name ?? id}」重启策略`,
        `已更新容器「${target?.name ?? id}」重启策略为 ${nextPolicy}`,
      );
      setContainers((prev) =>
        prev.map((item) => (item.id === id ? { ...item, restartPolicy: nextPolicy } : item)),
      );
      setStatusNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatWorkbenchMutationFeedback(
          'live',
          `更新容器「${target?.name ?? id}」重启策略`,
          '',
        ).message,
      );
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/containers/restart-policy', {
        id: target?.id ?? id,
        restartPolicy: nextPolicy,
      });
      if (!res.ok) {
        setStatusNotice(res.error || '更新容器重启策略失败');
        return;
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已更新容器「${target?.name ?? id}」重启策略为 ${nextPolicy}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleToggleContainerState = async (container: DockerContainerItem) => {
    if (isProtectedDockerContainer(container.name) || container.protectedSystem) {
      setStatusNotice('miot_central 为小米 NAS 系统核心容器，禁止停止或删除');
      return;
    }
    const action = container.state === 'running' || container.state === 'restarting' ? 'stop' : 'start';
    const nextState = action === 'start' ? 'running' : 'exited';
    const actionVerb = action === 'start' ? '启动' : '停止';
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `${actionVerb}容器「${container.name}」`,
        `已${actionVerb}容器「${container.name}」`,
      );
      setContainers((prev) =>
        prev.map((item) =>
          item.id === container.id
            ? {
                ...item,
                state: nextState,
                statusText: nextState === 'running' ? '运行中 · 刚刚启动' : '已停止 · 刚刚操作',
                cpuPercent: nextState === 'running' ? 2.4 : 0,
              }
            : item,
        ),
      );
      setStatusNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatWorkbenchMutationFeedback('live', `${actionVerb}容器「${container.name}」`, '').message,
      );
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; containers?: unknown[] }>(
        ctx,
        '/api/containers/action',
        { id: container.id, action },
      );
      if (!res.ok) {
        setStatusNotice(res.error || `${actionVerb}容器失败`);
        return;
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已${actionVerb}容器「${container.name}」`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleBatchContainerAction = async (action: 'start' | 'stop' | 'restart') => {
    if (selectedIds.length === 0) {
      return;
    }
    const label = action === 'start' ? '批量启动' : action === 'stop' ? '批量停止' : '批量重启';
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `${label} ${selectedIds.length} 个容器`,
        `已${label} ${selectedIds.length} 个选中容器`,
      );
      setStatusNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatWorkbenchMutationFeedback('live', `${label}容器`, '').message);
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/containers/action', {
        ids: selectedIds,
        action,
      });
      if (!res.ok) {
        setStatusNotice(res.error || `${label}失败`);
        return;
      }
      setSelectedIds([]);
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已完成${label}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handlePullImage = async () => {
    const trimmed = pullInput.trim();
    if (!trimmed) {
      return;
    }
    if (executionMode !== 'live') {
      const [repo, tag = 'latest'] = trimmed.split(':');
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `拉取镜像 ${repo}:${tag}`,
        `已加入镜像拉取队列并就绪：${repo}:${tag}`,
      );
      const now = Date.now();
      const newImg: DockerImageItem = {
        id: `sha256:${now.toString(16).slice(-6)}`,
        repository: repo,
        tag,
        sizeText: '312 MB',
        pulledAtMs: now,
        createdAtMs: now - 3600_000,
        pulledAtLabel: '刚刚拉取',
        createdAtLabel: '今日创建',
        inUse: false,
      };
      setImages((prev) => [newImg, ...prev]);
      setPullInput('');
      setStatusNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatWorkbenchMutationFeedback('live', `拉取镜像 ${trimmed}`, '').message,
      );
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在拉取镜像 ${trimmed}…`);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        operationId?: string;
        operationStatus?: string;
        status?: string;
        pulledImage?: string;
      }>(ctx, '/api/images/pull', { image: trimmed, waitTimeoutSec: 3 });
      if (!res.ok || !res.data) {
        setStatusNotice(res.error || '拉取镜像失败');
        return;
      }
      if (res.data.operationId && res.data.operationStatus !== 'succeeded') {
        const opRes = await pollDockerOperation(ctx, res.data.operationId);
        if (!opRes.ok) {
          setStatusNotice(opRes.error || '拉取镜像失败');
          return;
        }
      }
      setPullInput('');
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已完成镜像拉取：${res.data.pulledImage || trimmed}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleRemoveImage = async (img: DockerImageItem) => {
    const ref = img.tag && img.tag !== '<none>' ? `${img.repository}:${img.tag}` : img.id;
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `删除镜像 ${ref}`,
        `已删除镜像 ${ref}`,
      );
      setImages((prev) => prev.filter((item) => item.id !== img.id));
      setStatusNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatWorkbenchMutationFeedback('live', `删除镜像 ${ref}`, '').message);
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/images/remove', {
        image: ref,
      });
      if (!res.ok) {
        setStatusNotice(res.error || '删除镜像失败');
        return;
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已删除镜像：${ref}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleDeployCompose = async (fromModal: boolean) => {
    const resolvedStack = inferStackName();
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `验证并部署 Compose 编排栈 ${resolvedStack || 'media-stack'}`,
        `已验证 Compose 语法并下发 docker compose up -d (${resolvedStack || 'media-stack'})`,
      );
      if (fromModal) {
        setComposeModalOpen(false);
      }
      setStatusNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      if (fromModal) {
        setComposeModalOpen(false);
      }
      setStatusNotice(
        formatWorkbenchMutationFeedback('live', `验证并部署 Compose 编排栈 ${resolvedStack || ''}`, '')
          .message,
      );
      return;
    }
    if (!resolvedStack || !composeYaml.trim()) {
      setStatusNotice('请填写 Compose 编排栈名称（小写字母/数字/连字符）与 YAML 内容');
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在校验并部署 Compose 栈 ${resolvedStack}…`);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        operationId?: string;
        operationStatus?: string;
      }>(ctx, '/api/compose/up', {
        stackName: resolvedStack,
        yaml: composeYaml,
        waitTimeoutSec: 3,
      });
      if (!res.ok || !res.data) {
        setStatusNotice(res.error || 'Compose 校验或部署失败');
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        return;
      }
      if (res.data.operationId && res.data.operationStatus !== 'succeeded') {
        const opRes = await pollDockerOperation(ctx, res.data.operationId);
        if (!opRes.ok) {
          setStatusNotice(opRes.error || 'Compose 部署未完成');
          await fetchLiveOverview({ clearNoticeOnSuccess: false });
          return;
        }
      }
      if (fromModal) {
        setComposeModalOpen(false);
        restoreComposeTriggerFocus();
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已验证并部署 Compose 编排栈：${resolvedStack}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleInstallComposeEngine = async (sourceMode: 'official' | 'custom') => {
    const defaultVer = composeEngine?.defaultRelease.version || 'v2.40.3';
    const actionLabel =
      sourceMode === 'official'
        ? `安装官方受管 Compose 引擎 (${defaultVer})`
        : '从自定义 HTTPS 镜像源安装受管 Compose 引擎';
    if (executionMode === 'demo') {
      setStatusNotice(
        formatWorkbenchMutationFeedback(
          'demo',
          actionLabel,
          '演示模式下不执行真实网络下载；真实设备将在后台异步拉取、校验 SHA-256 与 ELF64 ARM64 头并原子落盘至受管目录。',
        ).message,
      );
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatWorkbenchMutationFeedback('live', actionLabel, '').message);
      return;
    }
    const trimmedUrl = composeCustomUrl.trim();
    const trimmedSha = composeCustomSha256.trim();
    if (sourceMode === 'custom' && !trimmedUrl.toLowerCase().startsWith('https://')) {
      setStatusNotice('自定义下载源必须以 https:// 开头');
      return;
    }
    setMutationBusy(true);
    setStatusNotice(
      sourceMode === 'official'
        ? `正在后台下载并校验官方 Compose ${defaultVer}（ELF64 AArch64 + SHA-256）…`
        : '正在后台从自定义 HTTPS 镜像源下载并校验官方可信 Compose SHA-256…',
    );
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        operationId?: string;
        operationStatus?: string;
        composeEngine?: unknown;
      }>(ctx, '/api/compose/engine/install', {
        sourceMode,
        url: sourceMode === 'custom' ? trimmedUrl : '',
        sha256: sourceMode === 'custom' ? trimmedSha : '',
        waitTimeoutSec: 3,
      });
      if (!res.ok || !res.data) {
        setStatusNotice(res.error || '受管 Compose 引擎安装失败');
        return;
      }
      if (res.data.operationId && res.data.operationStatus !== 'succeeded') {
        const opRes = await pollDockerOperation(ctx, res.data.operationId);
        if (!opRes.ok) {
          setStatusNotice(opRes.error || '受管 Compose 引擎安装未完成');
          return;
        }
      } else if (res.data.composeEngine) {
        const nextEng = normalizeDockerComposeEnginePayload(res.data.composeEngine);
        if (nextEng) {
          setComposeEngine(nextEng);
        }
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setComposeCustomOpen(false);
      setStatusNotice(
        sourceMode === 'official'
          ? `已完成受管 Compose 引擎 (${defaultVer}) 在线安装与校验`
          : '已从自定义 HTTPS 镜像源完成受管 Compose 引擎安装与官方 SHA-256 校验',
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const handleUninstallComposeEngine = async () => {
    const actionLabel = '卸载受管 Compose 引擎';
    if (executionMode === 'demo') {
      setStatusNotice(
        formatWorkbenchMutationFeedback(
          'demo',
          actionLabel,
          '演示模式下未安装真实二进制；真实设备仅移除受管二进制并保留全部 Compose 栈与 YAML。',
        ).message,
      );
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatWorkbenchMutationFeedback('live', actionLabel, '').message);
      return;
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
        setStatusNotice(res.error || '卸载受管 Compose 引擎失败');
        return;
      }
      if (res.data.composeEngine) {
        setComposeEngine(normalizeDockerComposeEnginePayload(res.data.composeEngine));
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice('已卸载受管 Compose 引擎（所有 Compose 编排栈与 YAML 定义均已保留）');
    } finally {
      setMutationBusy(false);
    }
  };

  return (
    <div className="hg-workbench-stack" data-testid="docker-workbench">
      {/* Top Summary Bento */}
      <section className="hg-dm-bento-grid" data-testid="docker-bento-summary">
        <article className="hg-dm-metric-card">
          <div className="hg-dm-card-head">
            <span className="hg-dm-card-label">运行中容器</span>
            <span className="hg-dm-card-icon">
              <HyperGlassIcon name="docker-box" size={17} />
            </span>
          </div>
          <div className="hg-dm-card-value hg-tabular-nums" data-testid="docker-bento-containers-val">
            {executionMode === 'demo' || liveSnapshotLoaded
              ? `${containers.filter((c) => c.state === 'running').length} / ${containers.length}`
              : '未获取'}
          </div>
          <div className="hg-dm-card-sub">
            {executionMode === 'demo' || liveSnapshotLoaded
              ? '受保护核心容器 miot_central 禁停保护已启用'
              : '尚未获取守护进程容器快照'}
          </div>
        </article>

        <article className="hg-dm-metric-card">
          <div className="hg-dm-card-head">
            <span className="hg-dm-card-label">本地镜像层</span>
            <span className="hg-dm-card-icon">
              <HyperGlassIcon name="image-layers" size={17} />
            </span>
          </div>
          <div className="hg-dm-card-value hg-tabular-nums" data-testid="docker-bento-images-val">
            {executionMode === 'demo' || liveSnapshotLoaded ? `${images.length} 个` : '未获取'}
          </div>
          <div className="hg-dm-card-sub">
            {executionMode === 'demo'
              ? '演示占用空间 2.47 GB · 支持增量复用'
              : liveSnapshotLoaded
                ? `已同步真实镜像快照 · ${images.filter((i) => i.inUse).length} 个使用中`
                : '尚未获取本地镜像层快照'}
          </div>
        </article>

        <article className="hg-dm-metric-card">
          <div className="hg-dm-card-head">
            <span className="hg-dm-card-label">Compose 编排与网络</span>
            <span className="hg-dm-card-icon">
              <HyperGlassIcon name="compose-topology" size={17} />
            </span>
          </div>
          <div className="hg-dm-card-value hg-tabular-nums" data-testid="docker-bento-compose-val">
            {executionMode === 'demo'
              ? '2 栈 · 3 网络'
              : liveSnapshotLoaded
                ? `${composeStacks.length} 栈${unconfirmedComposeDeployments.length > 0 ? ` · ${unconfirmedComposeDeployments.length} 待确认` : ''}`
                : '未获取'}
          </div>
          <div className="hg-dm-card-sub">
            {executionMode === 'demo'
              ? '演示沙箱拓扑状态'
              : liveSnapshotLoaded
                ? (() => {
                    const stackSummary =
                      composeStacks.length > 0
                        ? `已部署栈：${composeStacks
                            .map((s) => `${s.name}${s.pendingUpdate ? '（有待确认更新）' : ''}`)
                            .join('、')}`
                        : '当前尚未通过本面板部署 Compose 栈';
                    if (unconfirmedComposeDeployments.length === 0) {
                      return stackSummary;
                    }
                    const unconfirmedText = unconfirmedComposeDeployments
                      .map((u) => `${u.name}（${u.kind === 'update' ? '更新待确认' : '新建待确认'}）`)
                      .join('、');
                    return `${stackSummary} · 待核对部署：${unconfirmedText}`;
                  })()
                : '尚未连接 Docker 守护进程接口'}
          </div>
        </article>
      </section>

      {executionMode === 'live' && unconfirmedComposeDeployments.length > 0 ? (
        <div
          className="hg-modal-info-box"
          role="status"
          data-testid="docker-unconfirmed-compose-banner"
        >
          检测到未确认提交的 Compose 编排记录：
          {unconfirmedComposeDeployments
            .map((u) => `${u.name}（${u.kind === 'update' ? '更新待确认' : '新建待确认'}）`)
            .join('、')}
          。请在「Compose 编排」中核对并重新验证提交。
        </div>
      ) : null}

      {statusNotice ? (
        <div className="hg-modal-info-box" role="status" data-testid="docker-status-notice">
          {statusNotice}
        </div>
      ) : null}

      {/* Main Workbench Panel */}
      <section className="hg-dm-panel">
        <div className="hg-wb-toolbar">
          <div className="hg-segmented" role="tablist" aria-label="Docker 控制台视图切换">
            {(
              [
                ['containers', '容器管理'],
                ['images', '镜像仓库'],
                ['compose', 'Compose 编排'],
                ['volumes', '存储卷与网络'],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={activeTab === key}
                className={`hg-segmented-item ${activeTab === key ? 'is-active' : ''}`}
                onClick={() => setActiveTab(key)}
                data-testid={`docker-tab-${key}`}
              >
                {label}
              </button>
            ))}
          </div>

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
            {executionMode === 'live' ? (
              <button
                type="button"
                className="hg-btn"
                disabled={refreshingOverview || mutationBusy}
                onClick={() => void fetchLiveOverview()}
                data-testid="docker-refresh-btn"
              >
                <HyperGlassIcon name="refresh" size={14} className={refreshingOverview ? 'hg-spin' : ''} />
                <span>{refreshingOverview ? '正在刷新…' : '刷新状态'}</span>
              </button>
            ) : null}

            {activeTab === 'containers' && selectedIds.length > 0 ? (
              <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void handleBatchContainerAction('start')}
                >
                  启动所选 ({selectedIds.length})
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void handleBatchContainerAction('stop')}
                >
                  停止所选
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void handleBatchContainerAction('restart')}
                >
                  重启所选
                </button>
              </div>
            ) : null}

            {activeTab === 'containers' ? (
              <button
                id="docker-open-compose-modal-btn"
                type="button"
                className="hg-btn hg-btn-primary"
                onClick={() => setComposeModalOpen(true)}
                data-testid="docker-open-compose-modal"
              >
                <HyperGlassIcon name="compose-topology" size={15} />
                <span>Compose 编排部署</span>
              </button>
            ) : null}

            {activeTab === 'images' ? (
              <AdaptivePicker
                label="镜像排序方式"
                sheetTitle="选择镜像排序方式"
                variant="wheel"
                options={DOCKER_IMAGE_SORT_OPTIONS}
                value={imageSort}
                onChange={setImageSort}
                testId="docker-image-sort-picker"
              />
            ) : null}
          </div>
        </div>

        {/* Tab 1: Containers */}
        {activeTab === 'containers' ? (
          <div className="hg-dm-docker-list" data-testid="docker-containers-list">
            {containers.length === 0 ? (() => {
              const emptyPresentation = resolveDockerContainersEmptyState(
                executionMode,
                liveSnapshotLoaded,
              );
              return (
                <div className="hg-modal-info-box" data-testid={emptyPresentation.testId}>
                  {emptyPresentation.message}
                </div>
              );
            })() : null}
            {containers.map((container) => {
              const isProtected =
                Boolean(container.protectedSystem) ||
                isProtectedDockerContainer(container.name);
              const isChecked = selectedIds.includes(container.id);
              return (
                <div
                  key={container.id}
                  className={`hg-dm-docker-row ${isProtected ? 'is-system' : ''}`}
                  data-testid={`docker-container-row-${container.name}`}
                >
                  <div className="hg-dm-docker-main">
                    <div className="hg-dm-docker-title-row">
                      <label className="hg-check-label">
                        <input
                          type="checkbox"
                          className="hg-check-input"
                          checked={isChecked}
                          disabled={isProtected}
                          onChange={() => toggleSelectContainer(container.id)}
                          aria-label={`选择容器 ${container.name}`}
                        />
                        <span className="hg-check-box" aria-hidden="true">
                          {isChecked ? '✓' : ''}
                        </span>
                      </label>
                      <span className="hg-dm-docker-name">{container.name}</span>
                      <span
                        className={`hg-dm-status-pill ${
                          container.state === 'running'
                            ? 'hg-pill-ok'
                            : container.state === 'restarting'
                              ? 'hg-pill-warn'
                              : 'hg-pill-neutral'
                        }`}
                      >
                        {container.state === 'running'
                          ? '● 运行中'
                          : container.state === 'restarting'
                            ? '◌ 重启中'
                            : '○ 已停止'}
                      </span>
                      {isProtected ? (
                        <span
                          className="hg-dm-status-pill hg-pill-system"
                          data-testid="docker-miot-protected-badge"
                        >
                          系统核心容器 · 禁止停止或删除
                        </span>
                      ) : null}
                    </div>
                    <div className="hg-dm-docker-meta hg-tabular-nums">
                      <span>镜像：{container.image}</span>
                      <span>·</span>
                      <span>端口：{container.ports}</span>
                      <span>·</span>
                      <span>{container.statusText}</span>
                    </div>
                  </div>

                  <div className="hg-dm-docker-stats hg-tabular-nums">
                    <div className="hg-dm-docker-stat-cell">
                      <span>CPU 占用</span>
                      <strong>
                        {(Number.isFinite(container.cpuPercent) ? container.cpuPercent : 0).toFixed(1)}%
                      </strong>
                    </div>
                    <div className="hg-dm-docker-stat-cell">
                      <span>内存占用</span>
                      <strong>{container.memoryText}</strong>
                    </div>
                  </div>

                  {/* Category III Dual-Line Restart Policy Picker */}
                  <div style={{ minWidth: 240 }}>
                    <AdaptivePicker
                      label="重启策略"
                      sheetTitle={`设置「${container.name}」重启策略`}
                      variant="dual-line"
                      options={DOCKER_RESTART_POLICY_OPTIONS}
                      value={container.restartPolicy}
                      disabled={isProtected || mutationBusy}
                      onChange={(next) => void handleRestartPolicyChange(container.id, next)}
                      testId={`docker-restart-picker-${container.name}`}
                    />
                  </div>

                  <div className="hg-card-btn-pair">
                    <button
                      id={`docker-logs-btn-${container.name}`}
                      type="button"
                      className="hg-btn"
                      onClick={() => setLogContainer(container)}
                      data-testid={`docker-logs-btn-${container.name}`}
                    >
                      <HyperGlassIcon name="terminal-log" size={15} />
                      <span>日志</span>
                    </button>
                    <button
                      type="button"
                      className="hg-btn"
                      disabled={isProtected || mutationBusy}
                      onClick={() => void handleToggleContainerState(container)}
                      data-testid={`docker-toggle-btn-${container.name}`}
                    >
                      <HyperGlassIcon
                        name={
                          container.state === 'running' || container.state === 'restarting'
                            ? 'pause'
                            : 'play'
                        }
                        size={15}
                      />
                      <span>
                        {container.state === 'running' || container.state === 'restarting'
                          ? '停止'
                          : '启动'}
                      </span>
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        ) : null}

        {/* Tab 2: Images */}
        {activeTab === 'images' ? (
          <div className="hg-workbench-stack" data-testid="docker-images-view">
            <div className="hg-folder-new-row">
              <input
                type="text"
                className="hg-input"
                aria-label="镜像名称与标签"
                placeholder="输入镜像名称与标签（如 linuxserver/transmission:latest）"
                value={pullInput}
                onChange={(e) => setPullInput(e.target.value)}
              />
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={!pullInput.trim() || mutationBusy}
                onClick={() => void handlePullImage()}
              >
                <HyperGlassIcon name="download-install" size={15} />
                <span>拉取镜像</span>
              </button>
            </div>

            <div className="hg-dm-docker-list">
              {sortedImages.length === 0 ? (
                <div className="hg-modal-info-box" data-testid="docker-images-live-empty-state">
                  尚未获取到真实 Docker 本地镜像快照（真实设备模式下不展示任何演示镜像）。
                </div>
              ) : null}
              {sortedImages.map((img) => (
                <div
                  key={img.id}
                  className="hg-dm-docker-row"
                  data-testid={`docker-image-row-${img.repository}`}
                >
                  <div className="hg-dm-docker-main">
                    <div className="hg-dm-docker-title-row">
                      <span className="hg-dm-docker-name">
                        {img.repository}:{img.tag}
                      </span>
                      <span
                        className={`hg-dm-status-pill ${
                          img.inUse ? 'hg-pill-ok' : 'hg-pill-neutral'
                        }`}
                      >
                        {img.inUse ? '使用中' : '未挂载'}
                      </span>
                    </div>
                    <div className="hg-dm-docker-meta hg-tabular-nums">
                      <span>镜像 ID：{img.id}</span>
                      <span>·</span>
                      <span>{img.pulledAtLabel}</span>
                      <span>·</span>
                      <span>{img.createdAtLabel}</span>
                    </div>
                  </div>
                  <div className="hg-dm-docker-stat-cell hg-tabular-nums">
                    <span>体积</span>
                    <strong>{img.sizeText}</strong>
                  </div>
                  {!img.inUse ? (
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-danger"
                      disabled={mutationBusy}
                      onClick={() => void handleRemoveImage(img)}
                      data-testid={`docker-image-remove-${img.repository}`}
                    >
                      删除镜像
                    </button>
                  ) : null}
                </div>
              ))}
            </div>
          </div>
        ) : null}

        {/* Tab 3: Compose */}
        {activeTab === 'compose' ? (
          <div className="hg-workbench-stack" data-testid="docker-compose-view">
            {/* Compose Engine Status & On-Demand Managed Installer */}
            <div className="hg-modal-info-box" data-testid="docker-compose-engine-panel">
              <div className="hg-wb-toolbar">
                <div>
                  <h4 className="hg-dm-panel-title">
                      {executionMode === 'demo'
                      ? 'Compose 引擎 · 演示预览（v2.40.3）'
                      : !liveSnapshotLoaded || !composeEngine
                        ? 'Compose 引擎 · 正在探测本地运行环境'
                        : composeEngine.source === 'native_plugin'
                          ? `Compose 引擎 · 原生插件已就绪${composeEngine.version ? ` (${composeEngine.version})` : ''}`
                          : composeEngine.source === 'managed_binary'
                            ? `Compose 引擎 · 受管引擎已就绪${composeEngine.version ? ` (${composeEngine.version})` : ''}`
                            : composeEngine.source === 'external_binary'
                              ? `Compose 引擎 · 外部二进制已就绪${composeEngine.version ? ` (${composeEngine.version})` : ''}`
                              : composeEngine.managedInstalled &&
                                  composeEngine.managedTrusted === false
                                ? 'Compose 引擎 · 受管二进制未通过可信摘要校验（已禁止执行）'
                                : `Compose 引擎 · 未安装（推荐在线安装官方 ARM64 ${composeEngine.defaultRelease.version}）`}
                  </h4>
                  <p className="hg-dm-panel-kicker">
                    {executionMode === 'demo'
                      ? '仓库零捆绑二进制；真实设备将按「原生插件 → 受管路径 → 外部二进制」顺序探测并支持按需在线安装。'
                      : composeEngine?.available
                        ? `当前生效路径：${composeEngine.binaryPath} · 卸载受管引擎时将完整保留既有编排栈与 YAML 配置。`
                        : composeEngine?.managedInstalled &&
                            composeEngine.managedTrusted === false
                          ? composeEngine.managedUntrustedReason ||
                            '当前受管 Compose 二进制未匹配官方可信 SHA-256，已禁止探测与执行；请重新安装官方版本或卸载受管引擎。'
                          : `默认官方源锁定 ${composeEngine?.defaultRelease.version ?? 'v2.40.3'}（适配 Docker 20.10.17 / Engine API 1.41），后台异步拉取并校验 SHA-256 与 ELF64 ARM64 头，绝不修改 /data/docker。`}
                  </p>
                </div>
                <div className="hg-wb-actions">
                  <button
                    type="button"
                    className="hg-btn hg-btn-primary"
                    disabled={mutationBusy}
                    onClick={() => void handleInstallComposeEngine('official')}
                    data-testid="docker-compose-engine-install-official"
                  >
                    <HyperGlassIcon name="download-install" size={14} />
                    <span>
                      {composeEngine?.managedInstalled
                        ? `重新安装官方 ${composeEngine.defaultRelease.version}`
                        : `安装官方 ${composeEngine?.defaultRelease.version ?? 'v2.40.3'}`}
                    </span>
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-ghost"
                    disabled={mutationBusy}
                    onClick={() => setComposeCustomOpen((prev) => !prev)}
                    data-testid="docker-compose-engine-custom-toggle"
                  >
                    <span>{composeCustomOpen ? '收起镜像源' : '自定义 HTTPS 镜像源'}</span>
                  </button>
                  {composeEngine?.canUninstallManaged ? (
                    <button
                      type="button"
                      className="hg-btn hg-btn-danger"
                      disabled={mutationBusy}
                      onClick={() => void handleUninstallComposeEngine()}
                      data-testid="docker-compose-engine-uninstall"
                    >
                      <HyperGlassIcon name="close" size={14} />
                      <span>卸载受管引擎</span>
                    </button>
                  ) : null}
                </div>
              </div>
              {composeCustomOpen ? (
                <div className="hg-workbench-stack" data-testid="docker-compose-engine-custom-form">
                  <div>
                    <label className="hg-field-label" htmlFor="docker-compose-custom-url">
                      自定义 HTTPS 镜像地址（仅允许公网 https://，严禁 HTTP 或内网地址）
                    </label>
                    <input
                      id="docker-compose-custom-url"
                      type="url"
                      className="hg-input hg-tabular-nums"
                      placeholder="https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64"
                      value={composeCustomUrl}
                      onChange={(e) => setComposeCustomUrl(e.target.value)}
                      data-testid="docker-compose-custom-url-input"
                    />
                  </div>
                  <div>
                    <label className="hg-field-label" htmlFor="docker-compose-custom-sha256">
                      预期 SHA-256 校验摘要（可选；普通模式始终强制匹配官方可信摘要）
                    </label>
                    <input
                      id="docker-compose-custom-sha256"
                      type="text"
                      className="hg-input hg-tabular-nums"
                      placeholder={`留空则自动校验官方可信 SHA-256（${composeEngine?.defaultRelease.sha256 ?? 'd26373b19e89160546d15407516cc59f453030d9bc5b43ba7faf16f7b4980137'}）`}
                      value={composeCustomSha256}
                      onChange={(e) => setComposeCustomSha256(e.target.value)}
                      data-testid="docker-compose-custom-sha256-input"
                    />
                  </div>
                  <div className="hg-wb-actions">
                    <button
                      type="button"
                      className="hg-btn hg-btn-primary"
                      disabled={mutationBusy || !composeCustomUrl.trim()}
                      onClick={() => void handleInstallComposeEngine('custom')}
                      data-testid="docker-compose-engine-install-custom"
                    >
                      <span>从 HTTPS 镜像源安装受管引擎</span>
                    </button>
                  </div>
                </div>
              ) : null}
            </div>
            <div className="hg-wb-toolbar">
              <div>
                <h4 className="hg-dm-panel-title">
                  {executionMode === 'demo'
                    ? 'media-stack · docker-compose.yml'
                    : composeStackName.trim()
                      ? `${composeStackName.trim()} · docker-compose.yml`
                      : 'Compose 编排配置 · docker-compose.yml'}
                </h4>
                <p className="hg-dm-panel-kicker">
                  内嵌高对比度凹陷代码视口 (--surface-recessed)，支持一键校验与热更新
                </p>
              </div>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={(executionMode === 'live' && !composeYaml.trim()) || mutationBusy}
                onClick={() => void handleDeployCompose(false)}
              >
                <HyperGlassIcon name="check-circle" size={15} />
                <span>验证并部署 Compose</span>
              </button>
            </div>
            <div>
              <label className="hg-field-label" htmlFor="docker-compose-stack-name-input">
                编排栈名称（stackName，留空时将尝试从 YAML 顶层 name 字段提取）
              </label>
              <input
                id="docker-compose-stack-name-input"
                type="text"
                className="hg-input hg-tabular-nums"
                placeholder="例如 media-stack（仅允许小写字母、数字、连字符和下划线）"
                value={composeStackName}
                onChange={(e) => setComposeStackName(e.target.value)}
                data-testid="docker-compose-stack-name-input"
              />
            </div>
            {executionMode === 'live' &&
            (composeStacks.some((s) => s.pendingUpdate) || unconfirmedComposeDeployments.length > 0) ? (
              <div className="hg-modal-info-box" data-testid="docker-compose-unconfirmed-list">
                待核对 Compose 候选更新/未提交部署：
                {unconfirmedComposeDeployments.length > 0
                  ? unconfirmedComposeDeployments
                      .map((u) => `${u.name}（${u.kind === 'update' ? '更新待确认' : '新建待确认'}）`)
                      .join('、')
                  : composeStacks
                      .filter((s) => s.pendingUpdate)
                      .map((s) => `${s.name}（更新待确认）`)
                      .join('、')}
              </div>
            ) : null}
            <textarea
              className="hg-recessed-code"
              value={composeYaml}
              onChange={(e) => setComposeYaml(e.target.value)}
              placeholder={executionMode === 'live' ? '粘贴或输入 docker-compose.yml 配置内容…' : undefined}
              aria-label="Docker Compose YAML 编辑器"
              rows={11}
            />
          </div>
        ) : null}

        {/* Tab 4: Volumes & Networks */}
        {activeTab === 'volumes' ? (
          executionMode === 'live' ? (
            <div className="hg-modal-info-box" data-testid="docker-volumes-live-empty-state">
              尚未获取到真实 Docker 存储卷与网络拓扑快照（真实设备模式下不展示任何演示存储卷或虚拟网络数据）。
            </div>
          ) : (
          <div className="hg-wb-grid-2" data-testid="docker-volumes-view">
            <div className="hg-dm-drive-card">
              <div className="hg-dm-drive-head">
                <span className="hg-dm-drive-model">持久化存储卷 (Volumes)</span>
                <span className="hg-dm-status-pill hg-pill-ok">2 个活跃</span>
              </div>
              <div className="hg-dm-docker-meta hg-tabular-nums">
                <div>jellyfin_config · /var/lib/docker/volumes/jellyfin_config · 1.2 GB</div>
                <div>immich_pgdata · /var/lib/docker/volumes/immich_pgdata · 4.8 GB</div>
              </div>
            </div>
            <div className="hg-dm-drive-card">
              <div className="hg-dm-drive-head">
                <span className="hg-dm-drive-model">虚拟网络拓扑 (Networks)</span>
                <span className="hg-dm-status-pill hg-pill-system">3 个网络</span>
              </div>
              <div className="hg-dm-docker-meta hg-tabular-nums">
                <div>bridge (172.17.0.0/16) · 默认桥接</div>
                <div>miot_internal (172.18.0.0/24) · 系统隔离网络</div>
                <div>media_macvlan (192.168.31.0/24) · 局域网直通</div>
              </div>
            </div>
          </div>
          )
        ) : null}
      </section>

      {/* 3-Zone Container Logs Modal */}
      {logContainer ? (
        <div
          className="hg-modal-overlay"
          role="presentation"
          onClick={(e) => {
            if (e.target === e.currentTarget) {
              handleCloseLogsModal();
            }
          }}
          data-testid="docker-logs-modal"
        >
          <div
            ref={logsDialogRef}
            className="hg-modal-dialog hg-modal-wide"
            role="dialog"
            aria-modal="true"
            aria-label={`${logContainer.name} 容器日志`}
            tabIndex={-1}
          >
            <div className="hg-modal-header">
              <div>
                <h3 className="hg-modal-title">容器实时日志 · {logContainer.name}</h3>
                <p className="hg-modal-subtitle">镜像：{logContainer.image}</p>
              </div>
              <button
                type="button"
                className="hg-modal-close"
                aria-label="关闭日志弹窗"
                onClick={handleCloseLogsModal}
              >
                <HyperGlassIcon name="close" size={16} />
              </button>
            </div>
            <div className="hg-modal-body">
              <pre className="hg-recessed-code hg-tabular-nums" data-testid="docker-logs-output">
                {executionMode === 'demo'
                  ? `[2026-11-09 08:15:02] INFO  Starting container ${logContainer.name} (${logContainer.id})\n[2026-11-09 08:15:03] INFO  Listening on ${logContainer.ports}\n[2026-11-09 08:16:10] INFO  Healthcheck passed (restartPolicy=${logContainer.restartPolicy})\n[2026-11-09 08:20:00] INFO  Memory footprint stable at ${logContainer.memoryText}`
                  : liveLogsLoading
                    ? '正在读取容器实时日志…'
                    : (liveLogsText ??
                        '尚未连接到容器实时日志接口，无法读取真实日志（真实设备模式下不展示伪造日志）。')}
              </pre>
            </div>
            <div className="hg-modal-footer">
              <button type="button" className="hg-btn" onClick={handleCloseLogsModal}>
                关闭
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {/* 3-Zone Compose Modal */}
      {composeModalOpen ? (
        <div
          className="hg-modal-overlay"
          role="presentation"
          onClick={(e) => {
            if (e.target === e.currentTarget) {
              handleCloseComposeModal();
            }
          }}
          data-testid="docker-compose-modal"
        >
          <div
            ref={composeDialogRef}
            className="hg-modal-dialog hg-modal-wide"
            role="dialog"
            aria-modal="true"
            aria-label="Compose 编排部署"
            tabIndex={-1}
          >
            <div className="hg-modal-header">
              <div>
                <h3 className="hg-modal-title">新建 / 编辑 Compose 编排栈</h3>
                <p className="hg-modal-subtitle">在凹陷代码槽中编辑 YAML 并校验服务依赖</p>
              </div>
              <button
                type="button"
                className="hg-modal-close"
                aria-label="关闭 Compose 弹窗"
                onClick={handleCloseComposeModal}
              >
                <HyperGlassIcon name="close" size={16} />
              </button>
            </div>
            <div className="hg-modal-body">
              <div style={{ marginBottom: 12 }}>
                <label className="hg-field-label" htmlFor="docker-compose-modal-stack-name">
                  编排栈名称 (stackName)
                </label>
                <input
                  id="docker-compose-modal-stack-name"
                  type="text"
                  className="hg-input hg-tabular-nums"
                  placeholder="例如 media-stack"
                  value={composeStackName}
                  onChange={(e) => setComposeStackName(e.target.value)}
                />
              </div>
              <textarea
                className="hg-recessed-code"
                value={composeYaml}
                onChange={(e) => setComposeYaml(e.target.value)}
                placeholder={executionMode === 'live' ? '粘贴或输入 docker-compose.yml 配置内容…' : undefined}
                aria-label="Compose YAML 内容"
                rows={10}
              />
            </div>
            <div className="hg-modal-footer">
              <button
                type="button"
                className="hg-btn"
                onClick={handleCloseComposeModal}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={(executionMode === 'live' && !composeYaml.trim()) || mutationBusy}
                onClick={() => void handleDeployCompose(true)}
              >
                验证并部署
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
};
