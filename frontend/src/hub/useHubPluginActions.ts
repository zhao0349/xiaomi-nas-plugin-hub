import type React from 'react';
import { useCallback, useRef, useState } from 'react';
import type { PluginCardBusyAction } from '../components/PluginCard';
import { pushModal, type ModalStackState } from '../lib/modalStack';
import {
  extractActiveOperationFromPayload,
  type OperationSnapshot,
} from '../lib/operationState';
import {
  buildPluginMutationPayload,
  executePluginInfoRefresh,
  executePluginServiceControl,
  formatCleanDataSuccessToast,
  formatProjectionSuccessToast,
  formatStorageBytes,
  formatUninstallSuccessToast,
  getResidualCleanOptions,
  type CatalogPackage,
  type PluginCleanMode,
  type PluginInfoDetail,
  type PluginServiceAction,
} from '../lib/pluginCardState';
import type { ToastOptions } from '../lib/toastController';
import type { HubModalPayload, PendingHubOpMeta } from './types';

export interface UseHubPluginActionsParams {
  hubUrl: (relPath: string) => string;
  buildAuthedHeaders: (includeJson?: boolean, includeCsrf?: boolean) => Record<string, string>;
  clearAuthSession: (message?: string) => void;
  setBusyByPluginId: React.Dispatch<
    React.SetStateAction<Record<string, Exclude<PluginCardBusyAction, null>>>
  >;
  clearPluginBusy: (pkgId: string) => void;
  pendingHubOpMetaRef: React.RefObject<Map<string, PendingHubOpMeta>>;
  recordIncomingHubOperation: (op: OperationSnapshot) => void;
  fetchCatalog: (
    mode?: 'load' | 'refresh' | 'background' | 'silent',
    overrideSessionToken?: string,
  ) => Promise<void>;
  fetchUpdates: () => Promise<unknown>;
  refreshNotifications: () => Promise<void>;
  setModalState: React.Dispatch<React.SetStateAction<ModalStackState<HubModalPayload>>>;
  showToast: (message: string, options?: ToastOptions) => void;
}

export function useHubPluginActions({
  hubUrl,
  buildAuthedHeaders,
  clearAuthSession,
  setBusyByPluginId,
  clearPluginBusy,
  pendingHubOpMetaRef,
  recordIncomingHubOperation,
  fetchCatalog,
  fetchUpdates,
  refreshNotifications,
  setModalState,
  showToast,
}: UseHubPluginActionsParams) {
  const [uninstallCleanMode, setUninstallCleanMode] = useState<PluginCleanMode>('none');
  const [residualCleanMode, setResidualCleanMode] = useState<'config' | 'all'>('config');
  const [pluginInfoDetail, setPluginInfoDetail] = useState<PluginInfoDetail | null>(null);
  const pluginInfoRequest = useRef<AbortController | null>(null);
  const pluginInfoOpenIdRef = useRef<string | null>(null);
  const [pluginInfoLoading, setPluginInfoLoading] = useState<boolean>(false);
  const [pluginInfoError, setPluginInfoError] = useState<string | null>(null);
  const [pluginServiceError, setPluginServiceError] = useState<{
    pluginId: string;
    message: string;
  } | null>(null);
  const [storageExpanded, setStorageExpanded] = useState<boolean>(false);

  const runPluginMutation = useCallback(
    async (action: 'install' | 'uninstall', pkg: CatalogPackage, cleanMode: PluginCleanMode = 'none') => {
      setBusyByPluginId((prev) => ({ ...prev, [pkg.id]: action }));
      try {
        const effectiveCleanMode: PluginCleanMode = action === 'uninstall' ? cleanMode : 'none';
        const resp = await fetch(hubUrl(`api/${action}`), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({
            ...buildPluginMutationPayload(pkg.id, effectiveCleanMode),
            ...(action === 'install' && pkg.sourceId ? { sourceId: pkg.sourceId } : {}),
            waitTimeoutSec: action === 'install' ? 0 : 0.4,
          }),
        });

        const body = (await resp.json().catch(() => null)) as Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          error?: string;
        } | null;

        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return false;
        }

        if (!resp.ok || !body?.ok) {
          const conflictOp = extractActiveOperationFromPayload(body);
          if (conflictOp) {
            recordIncomingHubOperation(conflictOp);
          }
          throw new Error(body?.error || '操作未完成，请稍后重试');
        }

        if (resp.status === 202 || body.accepted) {
          const acceptedOp = extractActiveOperationFromPayload(body);
          if (acceptedOp) {
            pendingHubOpMetaRef.current.set(acceptedOp.operationId, {
              pluginName: pkg.name,
              cleanMode: action === 'uninstall' ? effectiveCleanMode : undefined,
            });
            recordIncomingHubOperation(acceptedOp);
          }
          if (action === 'install') {
            const startVerb =
              pkg.status === 'update_available'
                ? '开始更新'
                : pkg.status === 'entry_missing'
                  ? '开始修复部署'
                  : '开始安装';
            showToast(`${startVerb}：${pkg.name}`);
          } else {
            showToast(`开始卸载：${pkg.name}`);
          }
          return true;
        }

        showToast(
          action === 'install'
            ? `${pkg.name} 已部署完成`
            : formatUninstallSuccessToast(pkg.name, effectiveCleanMode),
        );
        void refreshNotifications();
        await fetchCatalog('refresh');
        void fetchUpdates();
        return true;
      } catch (err) {
        showToast(err instanceof Error ? err.message : '执行插件操作失败');
        return false;
      } finally {
        clearPluginBusy(pkg.id);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen plugin-action callback deps; defer semantic review to dedicated follow-up.
    [
      buildAuthedHeaders,
      clearAuthSession,
      clearPluginBusy,
      fetchCatalog,
      hubUrl,
      recordIncomingHubOperation,
      refreshNotifications,
      showToast,
    ],
  );

  const resolveIsExternalPlugin = useCallback(
    (pkg: CatalogPackage) =>
      Boolean(pkg.residualData?.isExternal ?? (pkg.extension && pkg.sourceId !== 'official')),
    [],
  );

  const runCleanPluginData = useCallback(
    async (pkg: CatalogPackage, cleanMode: 'config' | 'all') => {
      setBusyByPluginId((prev) => ({ ...prev, [pkg.id]: 'clean_data' }));
      try {
        const resp = await fetch(hubUrl('api/plugin/clean-data'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({
            id: pkg.id,
            cleanMode,
            confirmClean: true,
            waitTimeoutSec: 0.4,
          }),
        });

        const body = (await resp.json().catch(() => null)) as Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          error?: string;
        } | null;

        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return false;
        }

        if (!resp.ok || !body?.ok) {
          const conflictOp = extractActiveOperationFromPayload(body);
          if (conflictOp) {
            recordIncomingHubOperation(conflictOp);
          }
          throw new Error(body?.error || '清理残留数据失败，请稍后重试');
        }

        if (resp.status === 202 || body.accepted) {
          const acceptedOp = extractActiveOperationFromPayload(body);
          if (acceptedOp) {
            pendingHubOpMetaRef.current.set(acceptedOp.operationId, {
              pluginName: pkg.name,
              cleanMode,
            });
            recordIncomingHubOperation(acceptedOp);
          }
          showToast(`开始清理：${pkg.name}`);
          return true;
        }

        showToast(formatCleanDataSuccessToast(pkg.name, cleanMode));
        void refreshNotifications();
        await fetchCatalog('refresh');
        void fetchUpdates();
        return true;
      } catch (err) {
        showToast(err instanceof Error ? err.message : '清理残留数据失败');
        return false;
      } finally {
        clearPluginBusy(pkg.id);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen clean-data callback deps; defer semantic review to dedicated follow-up.
    [
      buildAuthedHeaders,
      clearAuthSession,
      clearPluginBusy,
      fetchCatalog,
      hubUrl,
      recordIncomingHubOperation,
      refreshNotifications,
      showToast,
    ],
  );

  const handleToggleProjection = useCallback(
    async (pkg: CatalogPackage, nextEnabled: boolean) => {
      setBusyByPluginId((prev) => ({ ...prev, [pkg.id]: 'projection' }));
      try {
        const resp = await fetch(hubUrl('api/native-projection'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({ id: pkg.id, enabled: nextEnabled, waitTimeoutSec: 0.4 }),
        });
        const body = (await resp.json().catch(() => null)) as Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          error?: string;
        } | null;
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return;
        }
        if (!resp.ok || !body?.ok) {
          const conflictOp = extractActiveOperationFromPayload(body);
          if (conflictOp) {
            recordIncomingHubOperation(conflictOp);
          }
          throw new Error(body?.error || '更新原生入口固定状态失败');
        }
        if (resp.status === 202 || body.accepted) {
          const acceptedOp = extractActiveOperationFromPayload(body);
          if (acceptedOp) {
            pendingHubOpMetaRef.current.set(acceptedOp.operationId, {
              pluginName: pkg.name,
              projectionEnabled: nextEnabled,
            });
            recordIncomingHubOperation(acceptedOp);
          }
          showToast(`「${pkg.name}」原生入口更新已转入后台执行`);
          return;
        }
        showToast(formatProjectionSuccessToast(pkg.name, nextEnabled));
        await fetchCatalog('refresh');
      } catch (err) {
        showToast(err instanceof Error ? err.message : '更新原生入口状态失败');
      } finally {
        clearPluginBusy(pkg.id);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen projection callback deps; defer semantic review to dedicated follow-up.
    [
      buildAuthedHeaders,
      clearAuthSession,
      clearPluginBusy,
      fetchCatalog,
      hubUrl,
      recordIncomingHubOperation,
      refreshNotifications,
      showToast,
    ],
  );

  const refreshPluginInfo = useCallback(
    async (pkgId: string, showLoading: boolean) => {
      await executePluginInfoRefresh({
        pkgId,
        showLoading,
        requestRef: pluginInfoRequest,
        fetchInfo: async (id, signal) => {
          const resp = await fetch(hubUrl(`api/plugin/info?id=${encodeURIComponent(id)}`), {
            method: 'GET',
            signal,
            credentials: 'same-origin',
            headers: buildAuthedHeaders(false, false),
          });
          const body = (await resp.json().catch(() => null)) as {
            ok?: boolean;
            plugin?: PluginInfoDetail;
            error?: string;
          } | null;
          return { status: resp.status, ok: resp.ok, body };
        },
        setLoading: setPluginInfoLoading,
        setDetail: setPluginInfoDetail,
        setError: setPluginInfoError,
        onAuthExpired: clearAuthSession,
      });
    },
    [buildAuthedHeaders, clearAuthSession, hubUrl],
  );

  const refreshPluginInfoRef = useRef(refreshPluginInfo);
  refreshPluginInfoRef.current = refreshPluginInfo;

  const handleOpenPluginInfo = useCallback(
    async (pkg: CatalogPackage, triggerId: string) => {
      pluginInfoOpenIdRef.current = pkg.id;
      setPluginInfoDetail(null);
      setPluginInfoError(null);
      setPluginServiceError(null);
      setStorageExpanded(false);
      setModalState((prev) =>
        pushModal(prev, {
          id: `info-${pkg.id}`,
          title: `插件信息 · ${pkg.name}`,
          triggerElementId: triggerId,
          payload: { kind: 'info', pkg },
        }),
      );
      await refreshPluginInfo(pkg.id, true);
    },
    [refreshPluginInfo, setModalState],
  );

  const handleControlPluginService = useCallback(
    async (pkg: CatalogPackage, action: PluginServiceAction) => {
      await executePluginServiceControl({
        pkg,
        action,
        sendRequest: async (id, act) => {
          const resp = await fetch(hubUrl(`api/plugin/${act}`), {
            method: 'POST',
            credentials: 'same-origin',
            headers: buildAuthedHeaders(true, true),
            body: JSON.stringify({ id, waitTimeoutSec: 3.0 }),
          });
          const body = (await resp.json().catch(() => null)) as (Record<string, unknown> & {
            ok?: boolean;
            accepted?: boolean;
            serviceStatus?: string;
            error?: string;
          }) | null;
          return { status: resp.status, ok: resp.ok, body };
        },
        extractActiveOperation: extractActiveOperationFromPayload,
        clearServiceError: (id) => {
          setPluginServiceError((prev) => (prev?.pluginId === id ? null : prev));
        },
        setBusy: (id, act) => {
          setBusyByPluginId((prev) => ({ ...prev, [id]: act }));
        },
        clearBusy: clearPluginBusy,
        onAuthExpired: clearAuthSession,
        recordIncomingOperation: recordIncomingHubOperation,
        recordPendingOperationMeta: (operationId, pluginName) => {
          pendingHubOpMetaRef.current.set(operationId, { pluginName });
        },
        applyServiceStatusToDetail: (id, serviceStatus) => {
          setPluginInfoDetail((prev) => (prev && prev.id === id ? { ...prev, serviceStatus } : prev));
        },
        refreshCatalog: (mode) => {
          void fetchCatalog(mode);
        },
        refreshOpenPluginInfo: (id) => {
          if (pluginInfoOpenIdRef.current === id) {
            void refreshPluginInfo(id, false);
          }
        },
        setServiceError: (id, message) => {
          setPluginServiceError({ pluginId: id, message });
        },
        showToast,
      });
    },
    [
      buildAuthedHeaders,
      clearAuthSession,
      clearPluginBusy,
      fetchCatalog,
      hubUrl,
      pendingHubOpMetaRef,
      recordIncomingHubOperation,
      refreshPluginInfo,
      setBusyByPluginId,
      showToast,
    ],
  );

  const handleClearPluginCache = useCallback(
    async (pkg: CatalogPackage) => {
      setBusyByPluginId((prev) => ({ ...prev, [pkg.id]: 'cache' }));
      try {
        const resp = await fetch(hubUrl('api/plugin/clear-cache'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({ id: pkg.id, waitTimeoutSec: 0.4 }),
        });
        const body = (await resp.json().catch(() => null)) as Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          freedBytes?: number;
          plugin?: PluginInfoDetail;
          error?: string;
        } | null;
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return;
        }
        if (!resp.ok || !body?.ok) {
          const conflictOp = extractActiveOperationFromPayload(body);
          if (conflictOp) {
            recordIncomingHubOperation(conflictOp);
          }
          throw new Error(body?.error || '清理插件缓存失败');
        }
        if (resp.status === 202 || body.accepted) {
          const acceptedOp = extractActiveOperationFromPayload(body);
          if (acceptedOp) {
            recordIncomingHubOperation(acceptedOp);
          }
          showToast(`开始清理缓存：${pkg.name}`);
          return;
        }
        if (body.plugin) {
          setPluginInfoDetail(body.plugin);
        }
        void refreshNotifications();
        showToast(
          `已清理「${pkg.name}」缓存 ${formatStorageBytes(body.freedBytes ?? 0)}（配置与 /nas/pool0 用户数据未受影响）`,
        );
      } catch (err) {
        showToast(err instanceof Error ? err.message : '清理插件缓存失败');
      } finally {
        clearPluginBusy(pkg.id);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen toggle callback deps; defer semantic review to dedicated follow-up.
    [buildAuthedHeaders, clearAuthSession, clearPluginBusy, hubUrl, recordIncomingHubOperation, showToast],
  );

  const handleOpenPlugin = useCallback(
    async (pkg: CatalogPackage) => {
      if (!pkg.entryUrl || !pkg.entryUrl.trim()) {
        return;
      }
      if (typeof window !== 'undefined' && typeof window.openManagedPlugin === 'function') {
        await window.openManagedPlugin(pkg);
        return;
      }
      showToast(`正在打开 ${pkg.name}`);
    },
    [showToast],
  );

  const handleRequestUninstall = useCallback(
    (pkg: CatalogPackage, triggerId: string) => {
      setUninstallCleanMode('none');
      setModalState((prev) =>
        pushModal(prev, {
          id: `uninstall-${pkg.id}`,
          title: `卸载「${pkg.name}」？`,
          triggerElementId: triggerId,
          payload: { kind: 'uninstall', pkg },
        }),
      );
    },
    [setModalState],
  );

  const handleRequestCleanData = useCallback(
    (pkg: CatalogPackage, triggerId: string) => {
      const opts = getResidualCleanOptions(pkg.id, pkg.residualData, resolveIsExternalPlugin(pkg));
      setResidualCleanMode(opts[0]?.mode ?? 'config');
      setModalState((prev) =>
        pushModal(prev, {
          id: `clean-data-${pkg.id}`,
          title: `清理「${pkg.name}」的残留数据？`,
          triggerElementId: triggerId,
          payload: { kind: 'clean-data', pkg },
        }),
      );
    },
    [resolveIsExternalPlugin, setModalState],
  );

  const cancelDownload = useCallback(
    async (operationId: string) => {
      try {
        const response = await fetch(hubUrl('api/install/cancel'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({ operationId }),
        });
        const result = await response.json();
        if (response.status === 401) clearAuthSession(result.error);
        if (!response.ok || !result.ok) throw new Error(result.error || '取消安装失败');
        void refreshNotifications();
      } catch (err) {
        showToast(err instanceof Error ? err.message : '取消安装失败');
      }
    },
    [buildAuthedHeaders, clearAuthSession, hubUrl, refreshNotifications, showToast],
  );

  return {
    uninstallCleanMode,
    setUninstallCleanMode,
    residualCleanMode,
    setResidualCleanMode,
    pluginInfoDetail,
    pluginInfoRequest,
    pluginInfoOpenIdRef,
    pluginInfoLoading,
    pluginInfoError,
    pluginServiceError,
    storageExpanded,
    setStorageExpanded,
    refreshPluginInfoRef,
    runPluginMutation,
    resolveIsExternalPlugin,
    runCleanPluginData,
    handleToggleProjection,
    handleOpenPluginInfo,
    handleControlPluginService,
    handleClearPluginCache,
    handleOpenPlugin,
    handleRequestUninstall,
    handleRequestCleanData,
    cancelDownload,
  };
}
