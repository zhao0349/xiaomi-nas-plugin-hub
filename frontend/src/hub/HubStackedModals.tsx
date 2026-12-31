import React, { useCallback, useRef, useState } from 'react';
import { DiagnosticsModal } from '../components/DiagnosticsModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassRadio } from '../components/HyperGlassRadio';
import { ModalStackHost } from '../components/ModalStack';
import type { PluginCardBusyAction } from '../components/PluginCard';
import { PluginRequirements } from '../components/PluginRequirements';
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
  assertNever,
  formatInstalledTime,
  formatStorageBytes,
  getResidualCleanOptions,
  getUninstallCleanOptions,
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
  const [pluginInfoLoading, setPluginInfoLoading] = useState<boolean>(false);
  const [pluginInfoError, setPluginInfoError] = useState<string | null>(null);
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

  const handleOpenPluginInfo = useCallback(
    async (pkg: CatalogPackage, triggerId: string) => {
      pluginInfoRequest.current?.abort();
      setPluginInfoDetail(null);
      setPluginInfoError(null);
      setStorageExpanded(false);
      setModalState((prev) =>
        pushModal(prev, {
          id: `info-${pkg.id}`,
          title: `插件信息 · ${pkg.name}`,
          triggerElementId: triggerId,
          payload: { kind: 'info', pkg },
        }),
      );

      const request = new AbortController();
      pluginInfoRequest.current = request;
      setPluginInfoLoading(true);
      try {
        const resp = await fetch(hubUrl(`api/plugin/info?id=${encodeURIComponent(pkg.id)}`), {
          method: 'GET',
          signal: request.signal,
          credentials: 'same-origin',
          headers: buildAuthedHeaders(false, false),
        });
        const body = (await resp.json().catch(() => null)) as {
          ok?: boolean;
          plugin?: PluginInfoDetail;
          error?: string;
        } | null;
        if (request.signal.aborted) return;
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          setPluginInfoError(authMsg);
          return;
        }
        if (!resp.ok || !body?.ok || !body.plugin) {
          throw new Error(body?.error || '获取插件详细信息失败');
        }
        setPluginInfoDetail(body.plugin);
      } catch (err) {
        if (!request.signal.aborted) {
          setPluginInfoError(err instanceof Error ? err.message : '加载插件详细信息失败');
        }
      } finally {
        if (!request.signal.aborted) setPluginInfoLoading(false);
      }
    },
    [buildAuthedHeaders, clearAuthSession, hubUrl],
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

export interface HubStackedModalsProps {
  controller: HubStackedModalsController;
  packages: CatalogPackage[];
  busyByPluginId: Record<string, Exclude<PluginCardBusyAction, null>>;
  resolveEffectiveBusyAction: (pkgId: string) => PluginCardBusyAction;
  resolveIsExternalPlugin: (pkg: CatalogPackage) => boolean;
  runCleanPluginData: (pkg: CatalogPackage, mode: 'config' | 'all') => Promise<boolean>;
  runPluginMutation: (
    action: 'install' | 'uninstall',
    pkg: CatalogPackage,
    cleanMode?: PluginCleanMode,
  ) => Promise<boolean>;
}

export const HubStackedModals: React.FC<HubStackedModalsProps> = ({
  controller,
  packages,
  busyByPluginId,
  resolveEffectiveBusyAction,
  resolveIsExternalPlugin,
  runCleanPluginData,
  runPluginMutation,
}) => {
  return (
    <ModalStackHost
      stack={controller.modalState.stack}
      lastRestoredTriggerId={controller.modalState.lastRestoredTriggerId}
      onPopTop={controller.handlePopTopModal}
      busy={controller.isModalBusy}
      renderBody={({ entry }) => {
        const payload = entry.payload;
        if (!payload) {
          return null;
        }
        if (payload.kind === 'diagnostics') {
          return (
            <DiagnosticsModal
              query={controller.diagnosticsQuery}
              packages={packages}
              loading={controller.diagnosticsLoading || controller.diagnosticsDownloading}
              error={controller.diagnosticsError}
              downloadNotice={controller.diagnosticsDownloadNotice}
              snapshot={controller.diagnosticsSnapshot}
              onQueryChange={controller.changeDiagnosticsQuery}
              requestLogSettings={controller.requestLogSettings}
            />
          );
        }
        const pkg = payload.pkg;
        if (payload.kind === 'info') {
          if (controller.pluginInfoLoading && !controller.pluginInfoDetail) {
            return (
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '12px 0' }}>
                <HyperGlassIcon name="spinner" size={18} className="hg-spin" />
                <span>正在统计插件元信息与 /data 受管占用…</span>
              </div>
            );
          }
          if (controller.pluginInfoError && !controller.pluginInfoDetail) {
            return (
              <div className="hg-modal-danger-box" role="alert">
                {controller.pluginInfoError}
              </div>
            );
          }
          const info = controller.pluginInfoDetail;
          if (!info) {
            return null;
          }
          const clearingCache = resolveEffectiveBusyAction(pkg.id) === 'cache';
          const st = info.storage;
          return (
            <div className="hg-plugin-info-wrap" data-testid={`hg-plugin-info-modal-${pkg.id}`}>
              <div className="hg-plugin-info-list">
                <PluginRequirements
                  official={
                    info.status !== 'external' &&
                    (info.signatureStatus === 'official' || (!info.signatureStatus && pkg.sourceId === 'official'))
                  }
                  extension={info.extension || pkg.extension}
                />
                <div className="hg-plugin-info-row">
                  <span>插件名称 / ID</span>
                  <strong className="tabular-nums">
                    {info.name}（{info.id}）
                  </strong>
                </div>
                <div className="hg-plugin-info-row">
                  {info.marketPackageAvailable === false ? (
                    <>
                      <span>{info.installedVersion ? '当前版本' : '记录版本'}</span>
                      <strong className="tabular-nums">{info.installedVersion || info.version}</strong>
                    </>
                  ) : (
                    <>
                      <span>当前版本 / 仓库版本</span>
                      <strong className="tabular-nums">
                        {info.installedVersion || '未安装'} / {info.version}
                      </strong>
                    </>
                  )}
                </div>
                {(info.dataVersion != null || info.storedDataVersion != null) && (
                  <div className="hg-plugin-info-row">
                    <span>数据格式版本</span>
                    <strong className="tabular-nums">
                      {info.dataVersion != null
                        ? `v${info.dataVersion}（兼容 v${info.minDataVersion ?? 1}–v${info.dataVersion}）`
                        : '未声明'}
                      {info.storedDataVersion != null ? ` · 设备留存 v${info.storedDataVersion}` : ''}
                    </strong>
                  </div>
                )}
                <div className="hg-plugin-info-row">
                  <span>安装时间</span>
                  <strong className="tabular-nums">{formatInstalledTime(info.installedAt)}</strong>
                </div>
                <div className="hg-plugin-info-row">
                  <span>安装来源</span>
                  <strong>{info.installSource}</strong>
                </div>
                {info.signerFingerprint && (
                  <div className="hg-plugin-info-row">
                    <span>签名公钥指纹（SHA-256）</span>
                    <code className="hg-info-code">{info.signerFingerprint}</code>
                  </div>
                )}
                <div className="hg-plugin-info-row">
                  <span>运行状态 / 端口</span>
                  <strong className="tabular-nums">
                    {info.serviceStatus} · 端口 {info.port}
                  </strong>
                </div>
                {info.unixSocket && (
                  <div className="hg-plugin-info-row">
                    <span>Unix Socket</span>
                    <code className="hg-info-code">{info.unixSocket}</code>
                  </div>
                )}
                <div className="hg-plugin-info-row">
                  <span>原生入口投影</span>
                  <strong>
                    {info.nativeProjected
                      ? `已固定${info.nativeProjectionKey ? `（${info.nativeProjectionKey}）` : ''}`
                      : info.nativeProjectionAvailable
                        ? '未固定'
                        : '未启用'}
                  </strong>
                </div>
                {info.installDir && (
                  <div className="hg-plugin-info-row">
                    <span>安装目录</span>
                    <code className="hg-info-code">{info.installDir}</code>
                  </div>
                )}
                {info.dataDirs.length > 0 && (
                  <div className="hg-plugin-info-row">
                    <span>配置与状态目录</span>
                    <code className="hg-info-code">{info.dataDirs.join(', ')}</code>
                  </div>
                )}
              </div>

              {st && (info.managed || st.dataBytes > 0 || st.managedContainer?.present) ? (
                <div className="hg-storage-accordion">
                  <button
                    type="button"
                    className="hg-storage-toggle"
                    data-testid={`hg-storage-toggle-${pkg.id}`}
                    aria-expanded={controller.storageExpanded}
                    onClick={() => controller.setStorageExpanded((prev) => !prev)}
                  >
                    <span>
                      <strong>{info.managed ? '存储占用' : '残留数据占用'}</strong>
                      <span className="hg-storage-sub">点击查看明细</span>
                    </span>
                    <span className="hg-storage-total tabular-nums">
                      <strong>{formatStorageBytes(st.totalBytes)}</strong>
                      <HyperGlassIcon
                        name="chevron-down"
                        size={16}
                        className={controller.storageExpanded ? 'hg-chevron-rotated' : ''}
                      />
                    </span>
                  </button>

                  {controller.storageExpanded && (
                    <div className="hg-storage-breakdown">
                      {info.managed && (
                        <div className="hg-storage-item">
                          <div>
                            <strong>插件本体</strong>
                          </div>
                          <span className="tabular-nums">{formatStorageBytes(st.appBytes)}</span>
                        </div>
                      )}
                      <div className="hg-storage-item">
                        <div>
                          <strong>用户数据（配置与状态）</strong>
                        </div>
                        <span className="tabular-nums">{formatStorageBytes(st.dataBytes)}</span>
                      </div>
                      {(info.managed || st.cacheBytes > 0) && (
                        <div className="hg-storage-item">
                          <div>
                            <strong>缓存</strong>
                          </div>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                            <span className="tabular-nums">{formatStorageBytes(st.cacheBytes)}</span>
                            {info.canClearCache && (
                              <button
                                type="button"
                                className="hg-btn hg-btn-glass hg-btn-sm"
                                data-testid={`hg-clear-cache-btn-${pkg.id}`}
                                disabled={!info.canClearCache || clearingCache || st.cacheBytes <= 0}
                                onClick={() => void controller.handleClearPluginCache(pkg)}
                              >
                                {clearingCache ? (
                                  <>
                                    <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
                                    <span>清理中…</span>
                                  </>
                                ) : (
                                  <>
                                    <HyperGlassIcon name="broom" size={14} />
                                    <span>清理缓存</span>
                                  </>
                                )}
                              </button>
                            )}
                          </div>
                        </div>
                      )}
                      {st.managedContainer && st.managedContainer.present && (
                        <div className="hg-storage-item">
                          <div>
                            <strong>受管容器（{st.managedContainer.name}）</strong>
                          </div>
                          <span className="tabular-nums">
                            {st.managedContainer.sizeText || '运行中/已创建'}
                          </span>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              ) : null}

              <div className="hg-modal-info-box" style={{ marginTop: 10, padding: '10px 12px', fontSize: 12.5 }}>
                {info.externalUserDataNote}
              </div>
            </div>
          );
        }

        if (payload.kind === 'clean-data') {
          const cleanOpts = getResidualCleanOptions(
            pkg.id,
            pkg.residualData,
            resolveIsExternalPlugin(pkg),
          );
          return (
            <div>
              <p style={{ margin: 0, color: 'var(--text-primary)', fontWeight: 500 }}>
                确认清理已卸载插件「{pkg.name}」留在当前 NAS 上的受管目录吗？
              </p>
              {cleanOpts.length === 0 ? (
                <div className="hg-modal-info-box" style={{ marginTop: 10, padding: '10px 12px', fontSize: 12.5 }}>
                  未检测到可清理的残留受管目录。
                </div>
              ) : (
                <>
                  <div
                    role="radiogroup"
                    aria-label="残留数据清理选项"
                    style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 10 }}
                  >
                    {cleanOpts.map((opt) => {
                      const selected = controller.residualCleanMode === opt.mode;
                      const radioId = `clean-data-${pkg.id}-${opt.mode}`;
                      return (
                        <HyperGlassRadio
                          key={opt.mode}
                          id={radioId}
                          name={`clean-data-mode-${pkg.id}`}
                          value={opt.mode}
                          checked={selected}
                          disabled={controller.isModalBusy}
                          onChange={() => controller.setResidualCleanMode(opt.mode)}
                          style={{
                            display: 'flex',
                            alignItems: 'flex-start',
                            gap: 8,
                            padding: '8px 10px',
                            borderRadius: 10,
                            border: selected
                              ? '1px solid rgba(220, 38, 38, 0.55)'
                              : '1px solid var(--border-hairline)',
                            background: selected ? 'var(--status-danger-bg)' : 'transparent',
                            fontSize: 13,
                            lineHeight: 1.45,
                          }}
                          label={
                            <span>
                              <strong
                                style={{
                                  display: 'block',
                                  color: selected ? 'var(--status-danger-text)' : 'var(--text-primary)',
                                  fontWeight: 600,
                                }}
                              >
                                {opt.label}
                              </strong>
                              <span
                                style={{
                                  display: 'block',
                                  fontSize: 12,
                                  color: 'var(--text-secondary)',
                                }}
                              >
                                {opt.description}
                              </span>
                            </span>
                          }
                        />
                      );
                    })}
                  </div>
                  <div className="hg-modal-danger-box" style={{ marginTop: 10, padding: '10px 12px', fontSize: 12.5 }}>
                    <div style={{ fontWeight: 600, color: 'var(--status-danger-text)', marginBottom: 2 }}>
                      不可逆清理提示（用户存储池与容器仍受保护）
                    </div>
                    <div>
                      将移除所选残留受管目录且不可恢复；
                      <strong>/nas/pool0 中的用户文件、现有 Docker 容器/镜像/存储卷及官方小米应用均不受影响</strong>
                      。
                    </div>
                  </div>
                </>
              )}
            </div>
          );
        }

        if (payload.kind !== 'uninstall') {
          return assertNever(payload);
        }
        const cleanOptions = getUninstallCleanOptions(pkg.id, resolveIsExternalPlugin(pkg));
        const isDestructiveClean = controller.uninstallCleanMode !== 'none';
        return (
          <div>
            <p style={{ margin: 0, color: 'var(--text-primary)', fontWeight: 500 }}>
              确认从当前 NAS 卸载受管插件「{pkg.name}」（版本{' '}
              <span className="tabular-nums">{pkg.installedVersion ?? pkg.version}</span>，端口{' '}
              <span className="tabular-nums">{pkg.port}</span>）吗？
            </p>
            <div
              role="radiogroup"
              aria-label="卸载清理选项"
              style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 10 }}
            >
              {cleanOptions.map((opt) => {
                const selected = controller.uninstallCleanMode === opt.mode;
                const radioId = `uninstall-clean-${pkg.id}-${opt.mode}`;
                return (
                  <HyperGlassRadio
                    key={opt.mode}
                    id={radioId}
                    name={`uninstall-clean-mode-${pkg.id}`}
                    value={opt.mode}
                    checked={selected}
                    disabled={controller.isModalBusy}
                    onChange={() => controller.setUninstallCleanMode(opt.mode)}
                    style={{
                      display: 'flex',
                      alignItems: 'flex-start',
                      gap: 8,
                      padding: '8px 10px',
                      borderRadius: 10,
                      border: selected
                        ? opt.destructive
                          ? '1px solid rgba(220, 38, 38, 0.55)'
                          : '1px solid var(--accent-primary, #2563eb)'
                        : '1px solid var(--border-hairline)',
                      background: selected
                        ? opt.destructive
                          ? 'var(--status-danger-bg)'
                          : 'var(--surface-recessed)'
                        : 'transparent',
                      fontSize: 13,
                      lineHeight: 1.45,
                    }}
                    label={
                      <span>
                        <strong
                          style={{
                            display: 'block',
                            color:
                              selected && opt.destructive
                                ? 'var(--status-danger-text)'
                                : 'var(--text-primary)',
                            fontWeight: 600,
                          }}
                        >
                          {opt.label}
                        </strong>
                        <span
                          style={{
                            display: 'block',
                            fontSize: 12,
                            color: 'var(--text-secondary)',
                          }}
                        >
                          {opt.description}
                        </span>
                      </span>
                    }
                  />
                );
              })}
            </div>
            <div
              className={isDestructiveClean ? 'hg-modal-danger-box' : 'hg-modal-info-box'}
              style={{ marginTop: 10, padding: '10px 12px', fontSize: 12.5 }}
            >
              <div
                style={{
                  fontWeight: 600,
                  color: isDestructiveClean ? 'var(--status-danger-text)' : 'var(--text-primary)',
                  marginBottom: 2,
                }}
              >
                {isDestructiveClean ? '不可逆清理提示（用户存储池与容器仍受保护）' : '数据与配置保留说明'}
              </div>
              <div>
                {isDestructiveClean ? (
                  <>
                    将同时移除所选插件可控配置/状态目录且不可恢复；
                    <strong>
                      /nas/pool0 中的用户文件、现有 Docker 容器/镜像/存储卷及官方小米应用均不受影响
                    </strong>
                    。
                  </>
                ) : (
                  <>
                    卸载操作仅停止并移除本插件的程序运行目录、systemd 服务单元与反向代理配置；
                    <strong>
                      您在 NAS 上的历史采样记录、下载文件、同步任务、断点与账号配置将完整保留
                    </strong>
                    ，后续重新安装时可无缝恢复。
                  </>
                )}
              </div>
            </div>
          </div>
        );
      }}
      renderFooter={({ entry, onRequestClose }) => {
        const payload = entry.payload;
        if (!payload) {
          return null;
        }
        if (payload.kind === 'diagnostics') {
          return (
            <>
              <button
                type="button"
                data-autofocus="true"
                className="hg-btn hg-btn-glass"
                disabled={controller.diagnosticsLoading || controller.diagnosticsDownloading}
                onClick={onRequestClose}
              >
                关闭
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-glass"
                disabled={
                  controller.diagnosticsLoading ||
                  controller.diagnosticsDownloading ||
                  !controller.diagnosticsSnapshot
                }
                onClick={() => void controller.handleCopyDiagnostics()}
              >
                <HyperGlassIcon name="copy" size={15} />
                <span>复制当前页 JSON</span>
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                data-testid="hg-diagnostics-download-btn"
                disabled={
                  controller.diagnosticsLoading ||
                  controller.diagnosticsDownloading ||
                  !controller.diagnosticsSnapshot
                }
                onClick={() => void controller.handleDownloadDiagnostics()}
              >
                <HyperGlassIcon
                  name={controller.diagnosticsDownloading ? 'spinner' : 'download-install'}
                  size={15}
                  className={controller.diagnosticsDownloading ? 'hg-spin' : ''}
                />
                <span>{controller.diagnosticsDownloading ? '准备下载中…' : '下载诊断 ZIP'}</span>
              </button>
            </>
          );
        }
        const pkg = payload.pkg;
        if (payload.kind === 'info') {
          return (
            <button
              type="button"
              data-autofocus="true"
              className="hg-btn hg-btn-primary"
              disabled={busyByPluginId[pkg.id] === 'cache'}
              onClick={onRequestClose}
            >
              关闭
            </button>
          );
        }
        if (payload.kind === 'clean-data') {
          const cleaning = busyByPluginId[pkg.id] === 'clean_data';
          const cleanOpts = getResidualCleanOptions(
            pkg.id,
            pkg.residualData,
            resolveIsExternalPlugin(pkg),
          );
          return (
            <>
              <button
                type="button"
                data-autofocus="true"
                className="hg-btn hg-btn-glass"
                disabled={cleaning}
                onClick={onRequestClose}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-danger-solid"
                disabled={cleaning || cleanOpts.length === 0}
                onClick={async () => {
                  const ok = await runCleanPluginData(pkg, controller.residualCleanMode);
                  if (ok) {
                    controller.closeStackedModalById(entry.id);
                  }
                }}
              >
                {cleaning ? (
                  <>
                    <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
                    <span>正在清理…</span>
                  </>
                ) : (
                  <>
                    <HyperGlassIcon name="trash-uninstall" size={15} />
                    <span>确认清理</span>
                  </>
                )}
              </button>
            </>
          );
        }
        const uninstalling = busyByPluginId[pkg.id] === 'uninstall';
        return (
          <>
            <button
              type="button"
              data-autofocus="true"
              className="hg-btn hg-btn-glass"
              disabled={uninstalling}
              onClick={onRequestClose}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-danger-solid"
              disabled={uninstalling}
              onClick={async () => {
                const ok = await runPluginMutation('uninstall', pkg, controller.uninstallCleanMode);
                if (ok) {
                  controller.setUninstallCleanMode('none');
                  controller.closeStackedModalById(entry.id);
                }
              }}
            >
              {uninstalling ? (
                <>
                  <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
                  <span>正在卸载…</span>
                </>
              ) : (
                <>
                  <HyperGlassIcon name="trash-uninstall" size={15} />
                  <span>{controller.uninstallCleanMode === 'none' ? '确认卸载' : '确认卸载并清理'}</span>
                </>
              )}
            </button>
          </>
        );
      }}
    />
  );
};
