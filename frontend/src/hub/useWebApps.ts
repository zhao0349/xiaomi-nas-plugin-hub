import { useCallback, useRef, useState } from 'react';
import type { WebAppCardItem } from '../lib/webApps';

export interface UseWebAppsOptions {
  hubUrl: (relPath: string) => string;
  sessionTokenRef: React.MutableRefObject<string>;
  buildAuthedHeaders: (includeJson?: boolean, includeCsrf?: boolean) => Record<string, string>;
  clearAuthSession: (message?: string) => void;
  showToast: (message: string) => void;
}

export function useWebApps({
  hubUrl,
  sessionTokenRef,
  buildAuthedHeaders,
  clearAuthSession,
  showToast,
}: UseWebAppsOptions) {
  const webAppsSeqRef = useRef<number>(0);
  const webAppsAbortRef = useRef<AbortController | null>(null);
  const [webApps, setWebApps] = useState<WebAppCardItem[]>([]);
  const [webAppReservedPorts, setWebAppReservedPorts] = useState<number[]>([18119, 18443]);
  const [webAppsLoading, setWebAppsLoading] = useState<boolean>(false);
  const [webAppDialogOpen, setWebAppDialogOpen] = useState<boolean>(false);
  const [webAppTriggerId, setWebAppTriggerId] = useState<string>('addWebAppCardBtn');
  const [editingWebApp, setEditingWebApp] = useState<WebAppCardItem | null>(null);
  const [busyWebAppKey, setBusyWebAppKey] = useState<string | null>(null);

  const fetchWebApps = useCallback(
    async (overrideSessionToken?: string) => {
      const reqSeq = ++webAppsSeqRef.current;
      webAppsAbortRef.current?.abort();
      const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
      webAppsAbortRef.current = controller;
      setWebAppsLoading(true);
      try {
        const headers: Record<string, string> = {};
        const activeSession =
          overrideSessionToken !== undefined ? overrideSessionToken : sessionTokenRef.current;
        if (activeSession) {
          headers['X-Hub-Session'] = activeSession;
        }
        const resp = await fetch(hubUrl('api/web-apps'), {
          method: 'GET',
          credentials: 'same-origin',
          cache: 'no-store',
          headers,
          signal: controller?.signal,
        });
        const body = (await resp.json().catch(() => null)) as {
          ok?: boolean;
          apps?: WebAppCardItem[];
          reservedPorts?: number[];
          error?: string;
        } | null;
        if (reqSeq !== webAppsSeqRef.current || controller?.signal.aborted) {
          return;
        }
        if (resp.status === 401) {
          clearAuthSession(body?.error || '登录会话已失效，请重新验证管理员身份');
          return;
        }
        if (resp.ok && body?.ok && Array.isArray(body.apps)) {
          setWebApps(body.apps);
          if (Array.isArray(body.reservedPorts)) {
            setWebAppReservedPorts(body.reservedPorts);
          }
        }
      } catch {
        // Keep current list on transient/aborted fetches
      } finally {
        if (webAppsAbortRef.current === controller) {
          webAppsAbortRef.current = null;
        }
        if (reqSeq === webAppsSeqRef.current) {
          setWebAppsLoading(false);
        }
      }
    },
    [clearAuthSession, hubUrl, sessionTokenRef],
  );

  const handleOpenAddWebApp = useCallback((triggerId: string) => {
    setEditingWebApp(null);
    setWebAppTriggerId(triggerId);
    setWebAppDialogOpen(true);
  }, []);

  const handleOpenEditWebApp = useCallback((card: WebAppCardItem, triggerId: string) => {
    setEditingWebApp(card);
    setWebAppTriggerId(triggerId);
    setWebAppDialogOpen(true);
  }, []);

  const handleCloseWebAppDialog = useCallback(() => {
    setWebAppDialogOpen(false);
    setEditingWebApp(null);
  }, []);

  const handleWebAppSaved = useCallback(
    (nextApps: WebAppCardItem[], saved: WebAppCardItem, wasEdit: boolean) => {
      setWebApps(nextApps.length > 0 ? nextApps : [saved]);
      setWebAppDialogOpen(false);
      setEditingWebApp(null);
      showToast(
        wasEdit
          ? `已更新「${saved.name}」卡片配置`
          : `已创建「${saved.name}」卡片${saved.pinned ? '并同步原生桌面入口' : ''}`,
      );
      void fetchWebApps();
    },
    [fetchWebApps, showToast],
  );

  const handleToggleWebAppPin = useCallback(
    async (card: WebAppCardItem) => {
      setBusyWebAppKey(card.key);
      try {
        const resp = await fetch(hubUrl('api/web-apps/pin'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({ key: card.key, pinned: !card.pinned }),
        });
        const body = (await resp.json().catch(() => null)) as {
          ok?: boolean;
          apps?: WebAppCardItem[];
          error?: string;
        } | null;
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return;
        }
        if (!resp.ok || !body?.ok) {
          throw new Error(body?.error || '更新原生桌面固定状态失败');
        }
        if (Array.isArray(body.apps)) {
          setWebApps(body.apps);
        } else {
          void fetchWebApps();
        }
        showToast(
          !card.pinned
            ? `已固定「${card.name}」到小米原生桌面`
            : `已取消「${card.name}」原生桌面固定`,
        );
      } catch (err) {
        showToast(err instanceof Error ? err.message : '更新原生桌面固定状态失败');
      } finally {
        setBusyWebAppKey(null);
      }
    },
    [buildAuthedHeaders, clearAuthSession, fetchWebApps, hubUrl, showToast],
  );

  const handleDeleteWebApp = useCallback(
    async (card: WebAppCardItem): Promise<boolean> => {
      setBusyWebAppKey(card.key);
      try {
        const resp = await fetch(hubUrl('api/web-apps/delete'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({ key: card.key }),
        });
        const body = (await resp.json().catch(() => null)) as {
          ok?: boolean;
          apps?: WebAppCardItem[];
          error?: string;
        } | null;
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return false;
        }
        if (!resp.ok || !body?.ok) {
          throw new Error(body?.error || '删除自定义 Web 应用卡片失败');
        }
        if (Array.isArray(body.apps)) {
          setWebApps(body.apps);
        } else {
          void fetchWebApps();
        }
        showToast(`已移除「${card.name}」卡片，宿主机 Docker 容器与数据保持不变`);
        return true;
      } catch (err) {
        showToast(err instanceof Error ? err.message : '删除自定义 Web 应用卡片失败');
        return false;
      } finally {
        setBusyWebAppKey(null);
      }
    },
    [buildAuthedHeaders, clearAuthSession, fetchWebApps, hubUrl, showToast],
  );

  const abortWebApps = useCallback(() => {
    webAppsSeqRef.current += 1;
    webAppsAbortRef.current?.abort();
    webAppsAbortRef.current = null;
  }, []);

  const resetWebAppsState = useCallback(() => {
    abortWebApps();
    setWebAppsLoading(false);
    setWebAppDialogOpen(false);
    setEditingWebApp(null);
    setBusyWebAppKey(null);
    setWebApps([]);
  }, [abortWebApps]);

  return {
    webApps,
    webAppReservedPorts,
    webAppsLoading,
    webAppDialogOpen,
    webAppTriggerId,
    editingWebApp,
    busyWebAppKey,
    fetchWebApps,
    handleOpenAddWebApp,
    handleOpenEditWebApp,
    handleCloseWebAppDialog,
    handleWebAppSaved,
    handleToggleWebAppPin,
    handleDeleteWebApp,
    abortWebApps,
    resetWebAppsState,
  };
}
