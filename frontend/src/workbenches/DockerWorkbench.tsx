import React, { useEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { useModalKeyboardFocus } from '../components/useModalKeyboardFocus';
import {
  DOCKER_IMAGE_SORT_OPTIONS,
  DOCKER_RESTART_POLICY_OPTIONS,
  type DockerContainerItem,
  type DockerImageItem,
  type DockerImageSortOrder,
  type DockerRestartPolicy,
  formatWorkbenchMutationFeedback,
  isProtectedDockerContainer,
  normalizeDockerOverviewPayload,
  resolveDockerContainersEmptyState,
  resolveDockerctlOverviewRequestTarget,
  sortDockerImages,
  type DockerComposeStackItem,
  type DockerUnconfirmedComposeDeploymentItem,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';

export interface DockerLiveSnapshotSeed {
  containers: DockerContainerItem[];
  images?: DockerImageItem[];
  composeStacks?: DockerComposeStackItem[];
  unconfirmedComposeDeployments?: DockerUnconfirmedComposeDeploymentItem[];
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
  const [liveSnapshotLoaded, setLiveSnapshotLoaded] = useState<boolean>(() =>
    executionMode === 'live' && initialLiveSnapshot !== null,
  );
  const [pullInput, setPullInput] = useState('');
  const [composeModalOpen, setComposeModalOpen] = useState(false);
  const [composeYaml, setComposeYaml] = useState(() =>
    executionMode === 'demo' ? DEFAULT_COMPOSE_YAML : '',
  );
  const [logContainer, setLogContainer] = useState<DockerContainerItem | null>(null);
  const [liveLogsText, setLiveLogsText] = useState<string | null>(null);
  const [liveLogsLoading, setLiveLogsLoading] = useState<boolean>(false);
  const [statusNotice, setStatusNotice] = useState<string | null>(null);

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
    setLiveSnapshotLoaded(executionMode === 'live' && initialLiveSnapshot !== null);
    setSelectedIds([]);
    setPullInput('');
    setComposeModalOpen(false);
    setComposeYaml(executionMode === 'demo' ? DEFAULT_COMPOSE_YAML : '');
    setLogContainer(null);
    setLiveLogsText(null);
    setLiveLogsLoading(false);
    setStatusNotice(null);
  }, [executionMode, initialLiveSnapshot]);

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
    const metaBasePath =
      typeof document !== 'undefined'
        ? document.querySelector<HTMLMetaElement>('meta[name="plugin-base-path"]')?.content
        : null;
    const metaSessionToken =
      typeof document !== 'undefined'
        ? document.querySelector<HTMLMetaElement>('meta[name="session-token"]')?.content
        : null;
    const target = resolveDockerctlOverviewRequestTarget(
      window.location.pathname,
      metaBasePath,
      metaSessionToken,
    );
    if (!target) {
      setLiveLogsLoading(false);
      setLiveLogsText(
        '尚未连接到容器实时日志接口，无法读取真实日志（真实设备模式下不展示伪造日志）。',
      );
      return;
    }
    let cancelled = false;
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 3500);
    setLiveLogsLoading(true);
    setLiveLogsText(null);
    const logsUrl = `${target.basePath}/api/containers/logs?id=${encodeURIComponent(logContainer.id)}&tail=200`;
    fetch(logsUrl, {
      method: 'GET',
      credentials: 'same-origin',
      cache: 'no-store',
      headers: target.headers,
      signal: controller.signal,
    })
      .then(async (res) => {
        const data = (await res.json().catch(() => null)) as Record<string, unknown> | null;
        if (!res.ok || !data || data.ok === false) {
          const errMsg =
            data && typeof data.error === 'string' && data.error.trim()
              ? data.error.trim()
              : `读取容器日志失败 (${res.status})`;
          throw new Error(errMsg);
        }
        return typeof data.logs === 'string' && data.logs.trim() ? data.logs : '(容器暂无日志输出)';
      })
      .then((logs) => {
        if (!cancelled) {
          setLiveLogsText(logs);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setLiveLogsText(
            err instanceof Error && err.name === 'AbortError'
              ? '读取容器实时日志超时（真实设备模式下不展示伪造日志）。'
              : err instanceof Error
                ? err.message
                : '读取容器实时日志失败（真实设备模式下不展示伪造日志）。',
          );
        }
      })
      .finally(() => {
        window.clearTimeout(timer);
        if (!cancelled) {
          setLiveLogsLoading(false);
        }
      });
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [executionMode, logContainer]);

  // Probe live backend /api/overview only in live mode under standalone /dockerctl route
  useEffect(() => {
    if (executionMode !== 'live' || typeof window === 'undefined') {
      return;
    }
    const metaBasePath =
      typeof document !== 'undefined'
        ? document.querySelector<HTMLMetaElement>('meta[name="plugin-base-path"]')?.content
        : null;
    const metaSessionToken =
      typeof document !== 'undefined'
        ? document.querySelector<HTMLMetaElement>('meta[name="session-token"]')?.content
        : null;
    const target = resolveDockerctlOverviewRequestTarget(
      window.location.pathname,
      metaBasePath,
      metaSessionToken,
    );
    if (!target) {
      return;
    }
    let cancelled = false;
    let timedOut = false;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, 3500);
    fetch(target.url, {
      method: 'GET',
      credentials: 'same-origin',
      cache: 'no-store',
      headers: target.headers,
      signal: controller.signal,
    })
      .then(async (res) => {
        const data = (await res.json().catch(() => null)) as Record<string, unknown> | null;
        if (!res.ok || (data && data.ok === false)) {
          const errText =
            data && typeof data.error === 'string' && data.error.trim()
              ? data.error.trim()
              : `读取 Docker 实时状态失败 (${res.status})`;
          throw new Error(errText);
        }
        const normalized = normalizeDockerOverviewPayload(data);
        if (!normalized) {
          throw new Error('读取 Docker 实时状态返回格式异常');
        }
        return normalized;
      })
      .then((normalized) => {
        if (cancelled) {
          return;
        }
        setLiveSnapshotLoaded(true);
        setContainers(normalized.containers);
        setImages(normalized.images);
        setComposeStacks(normalized.composeStacks);
        setUnconfirmedComposeDeployments(normalized.unconfirmedComposeDeployments);
        setStatusNotice(null);
      })
      .catch((err) => {
        if (cancelled) {
          return;
        }
        if (timedOut) {
          setStatusNotice('读取 Docker 实时状态超时，当前保持空状态等待重试');
          return;
        }
        if (controller.signal.aborted) {
          return;
        }
        setStatusNotice(
          err instanceof Error ? err.message : '读取 Docker 实时状态失败，当前保持空状态',
        );
      })
      .finally(() => window.clearTimeout(timer));
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [executionMode]);

  const sortedImages = useMemo(
    () => sortDockerImages(images, imageSort),
    [images, imageSort],
  );

  const toggleSelectContainer = (id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id],
    );
  };

  const handleRestartPolicyChange = (id: string, nextPolicy: DockerRestartPolicy) => {
    const target = containers.find((c) => c.id === id);
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `更新容器「${target?.name ?? id}」重启策略`,
      `已更新容器「${target?.name ?? id}」重启策略为 ${nextPolicy}`,
    );
    if (!feedback.allowedInFrontend) {
      setStatusNotice(feedback.message);
      return;
    }
    setContainers((prev) =>
      prev.map((item) => (item.id === id ? { ...item, restartPolicy: nextPolicy } : item)),
    );
    setStatusNotice(feedback.message);
  };

  const handleToggleContainerState = (container: DockerContainerItem) => {
    if (isProtectedDockerContainer(container.name) || container.protectedSystem) {
      setStatusNotice('miot_central 为小米 NAS 系统核心容器，禁止停止或删除');
      return;
    }
    const nextState = container.state === 'running' ? 'exited' : 'running';
    const actionVerb = nextState === 'running' ? '启动' : '停止';
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `${actionVerb}容器「${container.name}」`,
      `已${actionVerb}容器「${container.name}」`,
    );
    if (!feedback.allowedInFrontend) {
      setStatusNotice(feedback.message);
      return;
    }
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
  };

  const handlePullImage = () => {
    const trimmed = pullInput.trim();
    if (!trimmed) {
      return;
    }
    const [repo, tag = 'latest'] = trimmed.split(':');
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `拉取镜像 ${repo}:${tag}`,
      `已加入镜像拉取队列并就绪：${repo}:${tag}`,
    );
    if (!feedback.allowedInFrontend) {
      setStatusNotice(feedback.message);
      return;
    }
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
  };

  const handleDeployCompose = (fromModal: boolean) => {
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      '验证并部署 Compose 编排栈 media-stack',
      '已验证 Compose 语法并下发 docker compose up -d (media-stack)',
    );
    if (fromModal) {
      setComposeModalOpen(false);
    }
    setStatusNotice(feedback.message);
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
                      disabled={isProtected}
                      onChange={(next) => handleRestartPolicyChange(container.id, next)}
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
                      disabled={isProtected}
                      onClick={() => handleToggleContainerState(container)}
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
                disabled={!pullInput.trim()}
                onClick={handlePullImage}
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
                </div>
              ))}
            </div>
          </div>
        ) : null}

        {/* Tab 3: Compose */}
        {activeTab === 'compose' ? (
          <div className="hg-workbench-stack" data-testid="docker-compose-view">
            <div className="hg-wb-toolbar">
              <div>
                <h4 className="hg-dm-panel-title">
                  {executionMode === 'demo'
                    ? 'media-stack · docker-compose.yml'
                    : composeStacks[0]?.name
                      ? `${composeStacks[0].name} · docker-compose.yml`
                      : 'Compose 编排配置 · docker-compose.yml'}
                </h4>
                <p className="hg-dm-panel-kicker">
                  内嵌高对比度凹陷代码视口 (--surface-recessed)，支持一键校验与热更新
                </p>
              </div>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={executionMode === 'live' && !composeYaml.trim()}
                onClick={() => handleDeployCompose(false)}
              >
                <HyperGlassIcon name="check-circle" size={15} />
                <span>验证并部署 Compose</span>
              </button>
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
              <textarea
                className="hg-recessed-code"
                value={composeYaml}
                onChange={(e) => setComposeYaml(e.target.value)}
                placeholder={executionMode === 'live' ? '粘贴或输入 docker-compose.yml 配置内容…' : undefined}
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
                disabled={executionMode === 'live' && !composeYaml.trim()}
                onClick={() => handleDeployCompose(true)}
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
