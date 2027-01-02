import type React from 'react';
import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  extractActiveOperationFromPayload,
  type OperationSnapshot,
} from '../../../frontend/src/lib/operationState';
import {
  formatBackendUnavailableMessage,
  resolveWorkbenchRuntimeContext,
  workbenchApiPost,
} from '../../../frontend/src/lib/workbenchClient';
import { validateDockerImageRef } from '../../../frontend/src/utils/formValidators';
import { unexpectedRecoveryState } from './DockerStatusBanners';
import {
  filterSelectedContainerIds,
  isProtectedDockerContainer,
  normalizeDockerContainersList,
  normalizeDockerImagesList,
  normalizeDockerPendingContainerUpgrades,
  type DockerContainerItem,
  type DockerImageItem,
  type DockerPendingContainerUpgradeItem,
  type DockerRestartPolicy,
} from './model';

export interface UseContainerImageActionsOptions {
  containers: DockerContainerItem[];
  setContainers: React.Dispatch<React.SetStateAction<DockerContainerItem[]>>;
  containerStackFilter: string | null;
  selectedIds: string[];
  setSelectedIds: React.Dispatch<React.SetStateAction<string[]>>;
  setImages: React.Dispatch<React.SetStateAction<DockerImageItem[]>>;
  setPendingContainerUpgrades: React.Dispatch<
    React.SetStateAction<DockerPendingContainerUpgradeItem[]>
  >;
  containersRevisionRef: React.MutableRefObject<number>;
  imagesRevisionRef: React.MutableRefObject<number>;
  setMutationBusy: React.Dispatch<React.SetStateAction<boolean>>;
  setStatusNotice: (msg: string | null) => void;
  scheduleNotificationRefresh: () => void;
  fetchLiveOverview: (opts?: { clearNoticeOnSuccess?: boolean }) => Promise<boolean>;
  fetchLiveImages: (opts?: { clearNoticeOnSuccess?: boolean }) => Promise<boolean>;
  recordIncomingOperation: (op: OperationSnapshot) => void;
  handleOpenProtectedRestartModal: (container: DockerContainerItem) => void;
}

export function useContainerImageActions(options: UseContainerImageActionsOptions) {
  const {
    containers,
    setContainers,
    containerStackFilter,
    selectedIds,
    setSelectedIds,
    setImages,
    setPendingContainerUpgrades,
    containersRevisionRef,
    imagesRevisionRef,
    setMutationBusy,
    setStatusNotice,
    scheduleNotificationRefresh,
    fetchLiveOverview,
    fetchLiveImages,
    recordIncomingOperation,
    handleOpenProtectedRestartModal,
  } = options;

  const [pullInput, setPullInput] = useState('');
  const [pullImageError, setPullImageError] = useState<string | null>(null);

  const handleChangePullInput = useCallback((nextValue: string) => {
    setPullInput(nextValue);
    setPullImageError((prev) => (prev ? null : prev));
  }, []);

  const resetPullImageDraft = useCallback(() => {
    setPullInput('');
    setPullImageError(null);
  }, []);

  const handleRestartPolicyChange = async (id: string, nextPolicy: DockerRestartPolicy) => {
    const target = containers.find((c) => c.id === id);
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatBackendUnavailableMessage(`更新容器「${target?.name ?? id}」重启策略`),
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
      const updatedId = target?.id ?? id;
      containersRevisionRef.current += 1;
      setContainers((prev) =>
        prev.map((item) => (item.id === updatedId ? { ...item, restartPolicy: nextPolicy } : item)),
      );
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
    if (container.state === 'paused') return;
    const action = container.state === 'running' || container.state === 'restarting' ? 'stop' : 'start';
    const actionVerb = action === 'start' ? '启动' : '停止';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`${actionVerb}容器「${container.name}」`));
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
      const nextContainers = normalizeDockerContainersList(res.data?.containers);
      if (nextContainers) {
        containersRevisionRef.current += 1;
        setContainers(nextContainers);
        const validIds = new Set(nextContainers.map((c) => c.id));
        setSelectedIds((prev) => prev.filter((id) => validIds.has(id)));
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
      }
      setStatusNotice(`已${actionVerb}容器「${container.name}」`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleRecoverPendingUpgrade = async (
    tx: DockerPendingContainerUpgradeItem,
    action: 'rollback' | 'finalize',
  ) => {
    const label = action === 'rollback' ? '回滚到旧容器' : '确认保留新容器并清理备份';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`${label}（${tx.containerName}）`));
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        pendingContainerUpgrades?: unknown[];
      }>(ctx, '/api/containers/upgrade/recover', {
        transactionId: tx.transactionId,
        action,
        ...(action === 'finalize' && unexpectedRecoveryState(tx) ? { confirmedState: tx.newContainerState } : {}),
      });
      if (!res.ok || !res.data) {
        setStatusNotice(res.error || `${label}失败`);
        return;
      }
      if (Array.isArray(res.data.pendingContainerUpgrades)) {
        setPendingContainerUpgrades(
          normalizeDockerPendingContainerUpgrades(res.data.pendingContainerUpgrades),
        );
      } else {
        setPendingContainerUpgrades(previous => previous.filter(item => item.transactionId !== tx.transactionId));
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(
        action === 'rollback'
          ? `已将容器「${tx.containerName}」恢复为升级前备份容器并清理中断记录（旧镜像与卷数据均保留）`
          : `已确认保留容器「${tx.containerName}」新版本并清理旧备份容器（旧镜像仍保留）`,
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const displayedContainers = useMemo(
    () =>
      containerStackFilter
        ? containers.filter((c) => c.composeProject === containerStackFilter)
        : containers,
    [containers, containerStackFilter],
  );

  const visibleSelectedIds = useMemo(
    () => filterSelectedContainerIds(selectedIds, containers, containerStackFilter),
    [selectedIds, containers, containerStackFilter],
  );

  useEffect(() => {
    setSelectedIds((prev) => {
      const next = filterSelectedContainerIds(prev, containers, containerStackFilter);
      return next.length === prev.length ? prev : next;
    });
  }, [containers, containerStackFilter, setSelectedIds]);

  const handleBatchContainerAction = async (action: 'start' | 'stop' | 'restart') => {
    const targetIds = visibleSelectedIds;
    if (targetIds.length === 0) {
      return;
    }
    if (displayedContainers.some((c) => targetIds.includes(c.id) && c.state === 'paused')) {
      setStatusNotice('所选容器已暂停，请在 Docker 中恢复后再操作');
      return;
    }
    const label = action === 'start' ? '批量启动' : action === 'stop' ? '批量停止' : '批量重启';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`${label}容器`));
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; containers?: unknown[] }>(
        ctx,
        '/api/containers/action',
        {
          ids: targetIds,
          action,
        },
      );
      if (!res.ok) {
        if (action === 'restart' && res.errorCode === 'PROTECTED_CONTAINER_CONFIRM_REQUIRED') {
          const protectedItem = displayedContainers.find(
            (c) =>
              targetIds.includes(c.id) &&
              (Boolean(c.protectedSystem) || isProtectedDockerContainer(c.name)),
          );
          if (protectedItem) {
            handleOpenProtectedRestartModal(protectedItem);
            return;
          }
        }
        setStatusNotice(res.error || `${label}失败`);
        return;
      }
      setSelectedIds([]);
      const nextContainers = normalizeDockerContainersList(res.data?.containers);
      if (nextContainers) {
        containersRevisionRef.current += 1;
        setContainers(nextContainers);
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
      }
      setStatusNotice(`已完成${label}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handlePullImage = async () => {
    const trimmed = pullInput.trim();
    const imageCheck = validateDockerImageRef(trimmed);
    if (!imageCheck.valid) {
      setPullImageError(imageCheck.message);
      return;
    }
    setPullImageError(null);
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`拉取镜像 ${trimmed}`));
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在拉取镜像 ${trimmed}…`);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
          pulledImage?: string;
        }
      >(ctx, '/api/images/pull', { image: trimmed, waitTimeoutSec: 0.4 });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        setStatusNotice(res.error || '拉取镜像失败');
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          recordIncomingOperation(acceptedOp);
        }
        setPullInput('');
        setStatusNotice(`已转入后台拉取镜像：${trimmed}`);
        return;
      }
      setPullInput('');
      scheduleNotificationRefresh();
      await fetchLiveImages({ clearNoticeOnSuccess: false });
      setStatusNotice(`已完成镜像拉取：${res.data.pulledImage || trimmed}`);
    } finally {
      setMutationBusy(false);
    }
  };
  const handleRemoveImage = async (img: DockerImageItem): Promise<string | null> => {
    const ref = img.tag && img.tag !== '<none>' ? `${img.repository}:${img.tag}` : img.id;
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      const errMsg = formatBackendUnavailableMessage(`删除镜像 ${ref}`);
      setStatusNotice(errMsg);
      return errMsg;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        removedImage?: string;
        images?: unknown[];
      }>(ctx, '/api/images/remove', {
        image: ref,
      });
      if (!res.ok) {
        const errMsg = res.error || '删除镜像失败';
        setStatusNotice(errMsg);
        return errMsg;
      }
      const nextImages = normalizeDockerImagesList(res.data?.images);
      if (nextImages) {
        imagesRevisionRef.current += 1;
        setImages(nextImages);
      } else {
        await fetchLiveImages({ clearNoticeOnSuccess: false });
      }
      setStatusNotice(`已删除镜像：${ref}`);
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  return {
    displayedContainers,
    visibleSelectedIds,
    pullInput,
    pullImageError,
    handleChangePullInput,
    resetPullImageDraft,
    handleRestartPolicyChange,
    handleToggleContainerState,
    handleRecoverPendingUpgrade,
    handleBatchContainerAction,
    handlePullImage,
    handleRemoveImage,
  };
}
