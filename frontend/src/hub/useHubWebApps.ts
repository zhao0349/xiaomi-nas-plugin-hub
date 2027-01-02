import type React from 'react';
import { useCallback, useMemo, useRef, useState } from 'react';
import type { ToastOptions } from '../lib/toastController';
import { filterWebAppCards, type WebAppCardItem } from '../lib/webApps';

export interface UseHubWebAppsParams {
  searchQuery: string;
  sessionTokenRef: React.RefObject<string>;
  hubUrl: (relPath: string) => string;
  buildAuthedHeaders: (includeJson?: boolean, includeCsrf?: boolean) => Record<string, string>;
  clearAuthSession: (message?: string) => void;
  showToast: (message: string, options?: ToastOptions) => void;
}

export function useHubWebApps({
  searchQuery,
  sessionTokenRef,
  hubUrl,
  buildAuthedHeaders,
  clearAuthSession,
  showToast,
}: UseHubWebAppsParams) {
  const webAppsSeqRef = useRef<number>(0);
  const webAppsAbortRef = useRef<AbortController | null>(null);
  const [webApps, setWebApps] = useState<WebAppCardItem[]>([]);
  const [webAppReservedPorts, setWebAppReservedPorts] = useState<number[]>([18119, 18443]);
  const [webAppsLoading, setWebAppsLoading] = useState<boolean>(false);
  const [webAppDialogOpen, setWebAppDialogOpen] = useState<boolean>(false);
  const [webAppTriggerId, setWebAppTriggerId] = useState<string>('addWebAppCardBtn');
  const [editingWebApp, setEditingWebApp] = useState<WebAppCardItem | null>(null);
  const [busyWebAppKey, setBusyWebAppKey] = useState<string | null>(null);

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
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen auth/session callback deps; defer semantic review to dedicated follow-up.
    [clearAuthSession, hubUrl],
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

  const filteredWebApps = useMemo(
    () => filterWebAppCards(webApps, searchQuery),
    [webApps, searchQuery],
  );

  return {
    webApps,
    setWebApps,
    filteredWebApps,
    webAppReservedPorts,
    webAppsLoading,
    webAppDialogOpen,
    setWebAppDialogOpen,
    webAppTriggerId,
    editingWebApp,
    setEditingWebApp,
    busyWebAppKey,
    abortWebApps,
    resetWebAppsState,
    fetchWebApps,
    handleOpenAddWebApp,
    handleOpenEditWebApp,
    handleToggleWebAppPin,
    handleDeleteWebApp,
  };
}
