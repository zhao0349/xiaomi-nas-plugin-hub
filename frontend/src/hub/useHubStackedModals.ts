import type React from 'react';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { PluginCardBusyAction } from '../components/PluginCard';
import { copyTextToClipboard } from '../lib/clipboard';
import {
  DIAGNOSTICS_PREPARE_DOWNLOAD_ENDPOINT,
  buildScopedDiagnosticsEndpoint,
  diagnosticsExportOptions,
  newDiagnosticsQuery,
  serializeScopedDiagnosticsSnapshot,
  type DiagnosticsQuery,
  type LogSettings,
  type LogSettingsResponse,
  type ScopedDiagnosticsApiResponse,
  type ScopedDiagnosticsSnapshot,
} from '../lib/diagnosticsClient';
import {
  closeModalById,
  createModalStackState,
  popTopModal,
  pushModal,
  type ModalStackState,
} from '../lib/modalStack';
import { dispatchNasDownload, type NasPreparedNativeFile } from '../lib/nasDownload';
import { extractActiveOperationFromPayload, type OperationSnapshot } from '../lib/operationState';
import {
  executePluginInfoRefresh,
  formatStorageBytes,
  getResidualCleanOptions,
  type CatalogPackage,
  type PluginCleanMode,
  type PluginInfoDetail,
} from '../lib/pluginCardState';
import { readMicroAppPublicPath } from '../lib/workbenchClient';

export type HubModalPayload =
  | { kind: 'uninstall'; pkg: CatalogPackage }
  | { kind: 'clean-data'; pkg: CatalogPackage }
  | { kind: 'info'; pkg: CatalogPackage }
  | { kind: 'diagnostics' };

export interface UseHubStackedModalsOptions {
  hubPrefix: string;
  hubUrl: (relPath: string) => string;
  buildAuthedHeaders: (includeJson?: boolean, includeCsrf?: boolean) => Record<string, string>;
  clearAuthSession: (message?: string) => void;
  showToast: (message: string) => void;
  refreshNotifications: () => Promise<void> | void;
  publishNotification: (payload: {
    id: string;
    title: string;
    status: 'running' | 'succeeded' | 'failed';
    stage: string;
    detail?: string;
    error?: string;
    progressMode?: 'indeterminate';
    testId?: string;
    leaseMs?: number;
  }) => Promise<unknown> | void;
  busyByPluginId: Record<string, Exclude<PluginCardBusyAction, null>>;
  setBusyByPluginId: React.Dispatch<
    React.SetStateAction<Record<string, Exclude<PluginCardBusyAction, null>>>
  >;
  clearPluginBusy: (pkgId: string) => void;
  recordIncomingHubOperation: (op: OperationSnapshot) => void;
  resolveIsExternalPlugin: (pkg: CatalogPackage) => boolean;
}

export function useHubStackedModals({
  hubPrefix,
  hubUrl,
  buildAuthedHeaders,
  clearAuthSession,
  showToast,
  refreshNotifications,
  publishNotification,
  busyByPluginId,
  setBusyByPluginId,
  clearPluginBusy,
  recordIncomingHubOperation,
  resolveIsExternalPlugin,
}: UseHubStackedModalsOptions) {
  const [modalState, setModalState] = useState<ModalStackState<HubModalPayload>>(() =>
    createModalStackState<HubModalPayload>(),
  );
  const [uninstallCleanMode, setUninstallCleanMode] = useState<PluginCleanMode>('none');
  const [residualCleanMode, setResidualCleanMode] = useState<'config' | 'all'>('config');
  const [pluginInfoDetail, setPluginInfoDetail] = useState<PluginInfoDetail | null>(null);
  const pluginInfoRequest = useRef<AbortController | null>(null);
  const pluginInfoOpenIdRef = useRef<string | null>(null);
  const [pluginInfoLoading, setPluginInfoLoading] = useState<boolean>(false);
  const [pluginInfoError, setPluginInfoError] = useState<string | null>(null);
  const [pluginServiceError, setPluginServiceError] = useState<{ pluginId: string; message: string } | null>(null);
  const [storageExpanded, setStorageExpanded] = useState<boolean>(false);
  const [diagnosticsQuery, setDiagnosticsQuery] = useState<DiagnosticsQuery>(() => newDiagnosticsQuery());
  const [diagnosticsSnapshot, setDiagnosticsSnapshot] = useState<ScopedDiagnosticsSnapshot | null>(null);
  const diagnosticsAbortRef = useRef<AbortController | null>(null);
  const [diagnosticsLoading, setDiagnosticsLoading] = useState<boolean>(false);
  const [diagnosticsError, setDiagnosticsError] = useState<string | null>(null);
  const [diagnosticsDownloading, setDiagnosticsDownloading] = useState<boolean>(false);
  const [diagnosticsDownloadNotice, setDiagnosticsDownloadNotice] = useState<{
    tone: 'info' | 'error';
    text: string;
  } | null>(null);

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
    [refreshPluginInfo],
  );

  const clearServiceError = useCallback((id: string) => {
    setPluginServiceError((prev) => (prev?.pluginId === id ? null : prev));
  }, []);

  const setServiceError = useCallback((id: string, message: string) => {
    setPluginServiceError({ pluginId: id, message });
  }, []);

  const applyServiceStatusToDetail = useCallback((id: string, serviceStatus: string) => {
    setPluginInfoDetail((prev) => (prev && prev.id === id ? { ...prev, serviceStatus } : prev));
  }, []);

  const refreshOpenPluginInfo = useCallback(
    (id: string) => {
      if (pluginInfoOpenIdRef.current === id) {
        void refreshPluginInfo(id, false);
      }
    },
    [refreshPluginInfo],
  );

  const refreshOpenPluginInfoIfMatches = useCallback(
    (targetIds: readonly string[]) => {
      const openInfoId = pluginInfoOpenIdRef.current;
      if (openInfoId && targetIds.includes(openInfoId)) {
        void refreshPluginInfo(openInfoId, false);
      }
    },
    [refreshPluginInfo],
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
        const body = (await resp.json().catch(() => null)) as (Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          freedBytes?: number;
          plugin?: PluginInfoDetail;
          error?: string;
        }) | null;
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
    [
      buildAuthedHeaders,
      clearAuthSession,
      clearPluginBusy,
      hubUrl,
      recordIncomingHubOperation,
      refreshNotifications,
      setBusyByPluginId,
      showToast,
    ],
  );

  const handleRequestUninstall = useCallback((pkg: CatalogPackage, triggerId: string) => {
    setUninstallCleanMode('none');
    setModalState((prev) =>
      pushModal(prev, {
        id: `uninstall-${pkg.id}`,
        title: `卸载「${pkg.name}」？`,
        triggerElementId: triggerId,
        payload: { kind: 'uninstall', pkg },
      }),
    );
  }, []);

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
    [resolveIsExternalPlugin],
  );

  const handlePopTopModal = useCallback(() => {
    pluginInfoRequest.current?.abort();
    diagnosticsAbortRef.current?.abort();
    diagnosticsAbortRef.current = null;
    setUninstallCleanMode('none');
    setStorageExpanded(false);
    setModalState((prev) => popTopModal(prev));
  }, []);

  const loadDiagnosticsSnapshot = useCallback(
    async (query: DiagnosticsQuery) => {
      diagnosticsAbortRef.current?.abort();
      const controller = new AbortController();
      diagnosticsAbortRef.current = controller;
      setDiagnosticsLoading(true);
      setDiagnosticsSnapshot(null);
      setDiagnosticsError(null);
      setDiagnosticsDownloadNotice(null);
      if (query.scope === 'plugins' && query.pluginIds.length === 0) {
        diagnosticsAbortRef.current = null;
        setDiagnosticsLoading(false);
        return;
      }
      try {
        const resp = await fetch(hubUrl(buildScopedDiagnosticsEndpoint(query)), {
          cache: 'no-store',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(false, false),
          signal: controller.signal,
        });
        if (controller.signal.aborted) {
          return;
        }
        const body = (await resp.json().catch(() => null)) as ScopedDiagnosticsApiResponse | null;
        if (controller.signal.aborted) {
          return;
        }
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          setDiagnosticsError(authMsg);
          return;
        }
        if (!resp.ok || !body?.ok || !body.diagnostics) {
          throw new Error(body?.error || '生成诊断快照失败');
        }
        setDiagnosticsSnapshot(
          serializeScopedDiagnosticsSnapshot(body.diagnostics, query, body.filename, body.downloadBridge),
        );
      } catch (err) {
        if (controller.signal.aborted) {
          return;
        }
        setDiagnosticsError(err instanceof Error ? err.message : '生成诊断快照失败');
      } finally {
        if (diagnosticsAbortRef.current === controller) {
          diagnosticsAbortRef.current = null;
          setDiagnosticsLoading(false);
        }
      }
    },
    [buildAuthedHeaders, clearAuthSession, hubUrl],
  );

  const handleOpenDiagnostics = useCallback(
    (triggerId: string, pkg?: CatalogPackage) => {
      const query = newDiagnosticsQuery(pkg?.id);
      setDiagnosticsQuery(query);
      setDiagnosticsSnapshot(null);
      setDiagnosticsError(null);
      setDiagnosticsDownloadNotice(null);
      setModalState((prev) =>
        pushModal(prev, {
          id: 'hub-diagnostics',
          title: '日志与诊断',
          triggerElementId: triggerId,
          payload: { kind: 'diagnostics' },
        }),
      );
      void loadDiagnosticsSnapshot(query);
    },
    [loadDiagnosticsSnapshot],
  );

  const changeDiagnosticsQuery = useCallback(
    (query: DiagnosticsQuery, generate = true) => {
      setDiagnosticsQuery(query);
      if (generate) void loadDiagnosticsSnapshot(query);
      else {
        diagnosticsAbortRef.current?.abort();
        diagnosticsAbortRef.current = null;
        setDiagnosticsLoading(false);
        setDiagnosticsSnapshot(null);
        setDiagnosticsError(null);
        setDiagnosticsDownloadNotice(null);
      }
    },
    [loadDiagnosticsSnapshot],
  );

  const requestLogSettings = useCallback(
    async (settings?: LogSettings): Promise<LogSettingsResponse> => {
      const resp = await fetch(hubUrl('api/log-settings'), {
        method: settings ? 'POST' : 'GET',
        cache: 'no-store',
        credentials: 'same-origin',
        headers: buildAuthedHeaders(Boolean(settings), Boolean(settings)),
        ...(settings ? { body: JSON.stringify(settings) } : {}),
      });
      const body = await resp.json().catch(() => null);
      if (resp.status === 401) clearAuthSession(body?.error);
      if (!resp.ok || !body?.ok || !body.settings || !body.limits || !body.defaults) {
        throw new Error(body?.error || '无法读取或保存日志设置');
      }
      return body;
    },
    [buildAuthedHeaders, clearAuthSession, hubUrl],
  );

  const handleCopyDiagnostics = useCallback(async () => {
    if (!diagnosticsSnapshot) {
      return;
    }
    const copied = await copyTextToClipboard(diagnosticsSnapshot.text);
    if (copied) {
      showToast('已复制当前页诊断内容至剪贴板');
    } else {
      showToast('当前环境不支持直接写入剪贴板，请全选文本复制或点击下载文件');
    }
  }, [diagnosticsSnapshot, showToast]);

  const handleDownloadDiagnostics = useCallback(async () => {
    if (!diagnosticsSnapshot || diagnosticsDownloading) {
      return;
    }
    const filename = diagnosticsSnapshot.filename;
    const query = diagnosticsSnapshot.query;
    const notifId = `hub:diagnostics:${Date.now().toString(36)}`;
    const notifTitle = '导出诊断 ZIP';
    setDiagnosticsDownloading(true);
    setDiagnosticsDownloadNotice(null);
    showToast('开始导出诊断 ZIP');
    void publishNotification({
      id: notifId,
      title: notifTitle,
      status: 'running',
      stage: '正在打包并传输诊断快照',
      progressMode: 'indeterminate',
      testId: 'hub-diagnostics-notification-card',
      leaseMs: 90_000,
    });
    try {
      const assetBase = readMicroAppPublicPath() || undefined;
      const dispatched = await dispatchNasDownload({
        filename,
        prepareBrowserFile: async () => {
          const resp = await fetch(hubUrl(buildScopedDiagnosticsEndpoint(query, true)), {
            credentials: 'same-origin',
            cache: 'no-store',
            headers: buildAuthedHeaders(),
          });
          if (!resp.ok) {
            const body = await resp.json().catch(() => null);
            const message = body?.error || `下载诊断 ZIP 失败（HTTP ${resp.status}）`;
            if (resp.status === 401) clearAuthSession(message);
            throw new Error(message);
          }
          if (resp.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase() !== 'application/zip') {
            throw new Error('服务器未返回诊断 ZIP 文件，请刷新面板后重试。');
          }
          const name = /^attachment;\s*filename="([a-z0-9][a-z0-9._-]*\.zip)"$/i.exec(
            resp.headers.get('Content-Disposition') || '',
          )?.[1];
          return { blob: await resp.blob(), filename: name || filename };
        },
        capabilities: diagnosticsSnapshot.downloadBridge,
        ctx: { basePath: hubPrefix, assetBase },
        clientUnavailableHint: '请复制当前页，或使用独立局域网浏览器下载诊断 ZIP 文件。',
        prepareNativeFile: async () => {
          const resp = await fetch(hubUrl(DIAGNOSTICS_PREPARE_DOWNLOAD_ENDPOINT), {
            method: 'POST',
            cache: 'no-store',
            credentials: 'same-origin',
            headers: buildAuthedHeaders(true, true),
            body: JSON.stringify(diagnosticsExportOptions(query)),
          });
          const body = (await resp.json().catch(() => null)) as
            | (NasPreparedNativeFile & { ok?: boolean; error?: string })
            | null;
          if (resp.status === 401) {
            const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
            clearAuthSession(authMsg);
            throw new Error(authMsg);
          }
          if (!resp.ok || !body?.ok || !body.fileServicePath) {
            throw new Error(body?.error || '准备完整诊断导出文件失败');
          }
          return body;
        },
      });
      const resultText = dispatched.message || dispatched.error || '下载诊断文件失败';
      setDiagnosticsDownloadNotice({
        tone: dispatched.ok ? 'info' : 'error',
        text: resultText,
      });
      if (dispatched.ok) {
        void publishNotification({
          id: notifId,
          title: notifTitle,
          status: 'succeeded',
          stage: '已发起下载',
          detail: resultText,
          testId: 'hub-diagnostics-notification-card',
        });
        showToast(resultText);
      } else {
        void publishNotification({
          id: notifId,
          title: notifTitle,
          status: 'failed',
          stage: '导出失败',
          error: resultText,
          testId: 'hub-diagnostics-notification-card',
        });
        showToast(resultText);
      }
    } catch (err) {
      const errMsg = err instanceof Error ? err.message : '下载诊断文件失败';
      setDiagnosticsDownloadNotice({ tone: 'error', text: errMsg });
      void publishNotification({
        id: notifId,
        title: notifTitle,
        status: 'failed',
        stage: '导出失败',
        error: errMsg,
        testId: 'hub-diagnostics-notification-card',
      });
      showToast(errMsg);
    } finally {
      setDiagnosticsDownloading(false);
    }
  }, [
    buildAuthedHeaders,
    clearAuthSession,
    diagnosticsDownloading,
    diagnosticsSnapshot,
    hubPrefix,
    hubUrl,
    publishNotification,
    showToast,
  ]);

  const abortStackedModals = useCallback(() => {
    pluginInfoRequest.current?.abort();
    diagnosticsAbortRef.current?.abort();
    diagnosticsAbortRef.current = null;
  }, []);

  const resetStackedModalsState = useCallback(() => {
    abortStackedModals();
    setModalState(createModalStackState<HubModalPayload>());
    setUninstallCleanMode('none');
  }, [abortStackedModals]);

  const closeStackedModalById = useCallback((entryId: string) => {
    setModalState((prev) => closeModalById(prev, entryId));
  }, []);

  const topModalEntry = modalState.stack[modalState.stack.length - 1];
  const topModalPayload = topModalEntry?.payload;
  useEffect(() => {
    pluginInfoOpenIdRef.current = topModalPayload?.kind === 'info' ? topModalPayload.pkg.id : null;
  }, [topModalPayload]);
  const isModalBusy = Boolean(
    (topModalPayload && 'pkg' in topModalPayload && busyByPluginId[topModalPayload.pkg.id]) ||
      (topModalPayload?.kind === 'diagnostics' && (diagnosticsLoading || diagnosticsDownloading)),
  );

  return {
    modalState,
    uninstallCleanMode,
    setUninstallCleanMode,
    residualCleanMode,
    setResidualCleanMode,
    pluginInfoDetail,
    pluginInfoLoading,
    pluginInfoError,
    pluginServiceError,
    storageExpanded,
    setStorageExpanded,
    diagnosticsQuery,
    diagnosticsSnapshot,
    diagnosticsLoading,
    diagnosticsError,
    diagnosticsDownloading,
    diagnosticsDownloadNotice,
    isModalBusy,
    handleOpenPluginInfo,
    clearServiceError,
    setServiceError,
    applyServiceStatusToDetail,
    refreshOpenPluginInfo,
    refreshOpenPluginInfoIfMatches,
    handleClearPluginCache,
    handleRequestUninstall,
    handleRequestCleanData,
    handlePopTopModal,
    handleOpenDiagnostics,
    changeDiagnosticsQuery,
    requestLogSettings,
    handleCopyDiagnostics,
    handleDownloadDiagnostics,
    abortStackedModals,
    resetStackedModalsState,
    closeStackedModalById,
  };
}

export type HubStackedModalsController = ReturnType<typeof useHubStackedModals>;
