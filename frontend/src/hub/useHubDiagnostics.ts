import type React from 'react';
import { useCallback, useRef, useState } from 'react';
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
import { pushModal, type ModalStackState } from '../lib/modalStack';
import { dispatchNasDownload, type NasPreparedNativeFile } from '../lib/nasDownload';
import type { NotificationPublishInput } from '../lib/notificationCenter';
import type { NotificationPublishResult } from '../lib/notificationSyncController';
import type { CatalogPackage } from '../lib/pluginCardState';
import type { ToastOptions } from '../lib/toastController';
import { readMicroAppPublicPath } from '../lib/workbenchClient';
import type { HubModalPayload } from './types';

export interface UseHubDiagnosticsParams {
  hubPrefix: string;
  hubUrl: (relPath: string) => string;
  buildAuthedHeaders: (includeJson?: boolean, includeCsrf?: boolean) => Record<string, string>;
  clearAuthSession: (message?: string) => void;
  setModalState: React.Dispatch<React.SetStateAction<ModalStackState<HubModalPayload>>>;
  publishNotification: (input: NotificationPublishInput) => Promise<NotificationPublishResult>;
  showToast: (message: string, options?: ToastOptions) => void;
}

export function useHubDiagnostics({
  hubPrefix,
  hubUrl,
  buildAuthedHeaders,
  clearAuthSession,
  setModalState,
  publishNotification,
  showToast,
}: UseHubDiagnosticsParams) {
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

  const abortDiagnostics = useCallback(() => {
    diagnosticsAbortRef.current?.abort();
    diagnosticsAbortRef.current = null;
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
    [loadDiagnosticsSnapshot, setModalState],
  );

  const changeDiagnosticsQuery = useCallback(
    (query: DiagnosticsQuery, generate = true) => {
      setDiagnosticsQuery(query);
      if (generate) {
        void loadDiagnosticsSnapshot(query);
      } else {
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
          const name = /^attachment;\s*filename="([a-z0-9][a-z0-9._-]*\.zip)"$/i
            .exec(resp.headers.get('Content-Disposition') || '')?.[1];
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

  return {
    diagnosticsQuery,
    diagnosticsSnapshot,
    diagnosticsLoading,
    diagnosticsError,
    diagnosticsDownloading,
    diagnosticsDownloadNotice,
    abortDiagnostics,
    handleOpenDiagnostics,
    changeDiagnosticsQuery,
    requestLogSettings,
    handleCopyDiagnostics,
    handleDownloadDiagnostics,
  };
}
