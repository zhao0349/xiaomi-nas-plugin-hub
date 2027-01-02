import type React from 'react';
import {
  getActiveElementInRoot,
  scheduleFocusAfterRemoval,
} from '../../components/useModalKeyboardFocus';
import {
  extractActiveOperationFromPayload,
  type OperationSnapshot,
} from '../../lib/operationState';
import {
  formatBackendUnavailableMessage,
  resolveWorkbenchRuntimeContext,
  workbenchApiPost,
} from '../../lib/workbenchClient';
import {
  type DownloadManagedEngineSnapshot,
  normalizeDownloadEngineStatusPayload,
} from './model';
import type { DownloadProviderId } from './types';

export interface UseDownloadEngineActionsParams {
  providerId: DownloadProviderId;
  isQb: boolean;
  mutationBusy: boolean;
  engineImageInput: string;
  engineMirrorPrefix: string;
  natModalAction: 'enable' | 'disable' | null;
  natAckChecked: boolean;
  containerRef: React.RefObject<HTMLDivElement | null>;
  mountedRef: React.RefObject<boolean>;
  engineSnapshotRef: React.MutableRefObject<DownloadManagedEngineSnapshot | null>;
  beginMutation: () => void;
  setMutationBusy: React.Dispatch<React.SetStateAction<boolean>>;
  setNotice: (msg: string | null) => void;
  setEngineSnapshot: React.Dispatch<React.SetStateAction<DownloadManagedEngineSnapshot | null>>;
  setEngineLoadError: React.Dispatch<React.SetStateAction<string | null>>;
  setEngineConfigExpanded: React.Dispatch<React.SetStateAction<boolean>>;
  setNatModalAction: React.Dispatch<React.SetStateAction<'enable' | 'disable' | null>>;
  setNatAckChecked: React.Dispatch<React.SetStateAction<boolean>>;
  setNatModalError: React.Dispatch<React.SetStateAction<string | null>>;
  recordIncomingOperation: (op: OperationSnapshot) => void;
  scheduleNotificationRefresh: () => void;
  fetchLiveStatus: () => Promise<boolean>;
}

export function useDownloadEngineActions(params: UseDownloadEngineActionsParams) {
  const {
    providerId,
    isQb,
    mutationBusy,
    engineImageInput,
    engineMirrorPrefix,
    natModalAction,
    natAckChecked,
    containerRef,
    mountedRef,
    engineSnapshotRef,
    beginMutation,
    setMutationBusy,
    setNotice,
    setEngineSnapshot,
    setEngineLoadError,
    setEngineConfigExpanded,
    setNatModalAction,
    setNatAckChecked,
    setNatModalError,
    recordIncomingOperation,
    scheduleNotificationRefresh,
    fetchLiveStatus,
  } = params;

  const handleDeployManagedEngine = async () => {
    const actionLabel = `部署受管 ${isQb ? 'qBittorrent' : 'Motrix'} 下载引擎容器`;
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice(formatBackendUnavailableMessage(actionLabel));
      return;
    }
    beginMutation();
    setNotice(`正在提交受管 ${isQb ? 'qBittorrent' : 'Motrix'} 容器部署请求…`);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
          engineStatus?: unknown;
        }
      >(ctx, '/api/engine/deploy', {
        image: engineImageInput.trim(),
        mirrorPrefix: engineMirrorPrefix.trim(),
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        setNotice(res.error || '受管下载引擎部署失败');
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          recordIncomingOperation(acceptedOp);
        }
        setNotice(`已转入后台部署受管 ${isQb ? 'qBittorrent' : 'Motrix'} 引擎，可随时查看实时进度`);
        return;
      } else if (res.data.engineStatus) {
        const nextSnap = normalizeDownloadEngineStatusPayload(res.data.engineStatus, providerId);
        if (nextSnap) {
          engineSnapshotRef.current = nextSnap;
          setEngineSnapshot(nextSnap);
          setEngineLoadError(null);
        }
      }
      scheduleNotificationRefresh();
      await fetchLiveStatus();
      setEngineConfigExpanded(false);
      setNotice(`受管 ${isQb ? 'qBittorrent' : 'Motrix'} 下载引擎容器已部署并启动`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleManagedEngineAction = async (action: 'start' | 'stop') => {
    const actionLabel = `${action === 'start' ? '启动' : '停止'}受管 ${isQb ? 'qBittorrent' : 'Motrix'} 容器`;
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice(formatBackendUnavailableMessage(actionLabel));
      return;
    }
    beginMutation();
    try {
      const res = await workbenchApiPost<{ ok?: boolean; engineStatus?: unknown }>(
        ctx,
        '/api/engine/action',
        { action },
      );
      if (!res.ok || !res.data) {
        setNotice(res.error || `${actionLabel}失败`);
        return;
      }
      if (res.data.engineStatus) {
        const nextSnap = normalizeDownloadEngineStatusPayload(res.data.engineStatus, providerId);
        if (nextSnap) {
          engineSnapshotRef.current = nextSnap;
          setEngineSnapshot(nextSnap);
          setEngineLoadError(null);
        }
      }
      await fetchLiveStatus();
      setNotice(`已完成${actionLabel}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleUninstallManagedEngine = async (): Promise<string | null> => {
    const actionLabel = `卸载受管 ${isQb ? 'qBittorrent' : 'Motrix'} 容器`;
    const originEl = getActiveElementInRoot(containerRef.current);
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      const errMsg = formatBackendUnavailableMessage(actionLabel);
      setNotice(errMsg);
      return errMsg;
    }
    beginMutation();
    setNotice('正在卸载受管下载引擎容器（已下载文件与配置目录将完整保留）…');
    try {
      const res = await workbenchApiPost<{ ok?: boolean; engineStatus?: unknown }>(
        ctx,
        '/api/engine/uninstall',
        {},
      );
      if (!res.ok || !res.data) {
        const errMsg = res.error || '卸载受管下载引擎失败';
        setNotice(errMsg);
        return errMsg;
      }
      if (res.data.engineStatus) {
        const nextSnap = normalizeDownloadEngineStatusPayload(res.data.engineStatus, providerId);
        if (nextSnap) {
          engineSnapshotRef.current = nextSnap;
          setEngineSnapshot(nextSnap);
          setEngineLoadError(null);
        }
      }
      await fetchLiveStatus();
      setNotice('已卸载受管下载引擎容器（全部已下载文件与引擎配置目录均已完整保留）');
      scheduleFocusAfterRemoval(
        containerRef.current,
        ['download-engine-deploy-btn', 'download-nat-open-modal-btn'],
        originEl,
      );
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  const handleConfirmBridgeNatMutation = async () => {
    if (!natModalAction || !natAckChecked || mutationBusy) {
      return;
    }
    setNatModalError(null);
    const targetEnabled = natModalAction === 'enable';
    const actionLabel = targetEnabled ? '开启宿主机 docker0 出网 NAT' : '撤销宿主机 docker0 出网 NAT';
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNatModalError(formatBackendUnavailableMessage(actionLabel));
      return;
    }
    beginMutation();
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/engine/bridge-nat', {
        enabled: targetEnabled,
        confirmNatMutation: true,
      });
      if (!mountedRef.current) return;
      if (!res.ok || !res.data) {
        setNatModalError(res.error || `${actionLabel}失败`);
        return;
      }
      setNatModalAction(null);
      setNatAckChecked(false);
      setNatModalError(null);
      await fetchLiveStatus();
      setNotice(
        targetEnabled
          ? '已写入 docker0 POSTROUTING MASQUERADE 出网规则并持久化（未改动 FORWARD 链）'
          : '已撤销 docker0 POSTROUTING MASQUERADE 出网规则并清除开机重放标记',
      );
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  return {
    handleDeployManagedEngine,
    handleManagedEngineAction,
    handleUninstallManagedEngine,
    handleConfirmBridgeNatMutation,
  };
}
