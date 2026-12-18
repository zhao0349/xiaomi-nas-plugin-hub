import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import {
  NOTIFICATION_ACTIVE_POLL_MS,
  NOTIFICATION_HEARTBEAT_INTERVAL_MS,
  NOTIFICATION_IDLE_POLL_MS,
  TOAST_AUTO_DISMISS_MS,
  createNotificationBroadcastChannel,
  isNotificationActive,
  mergeNotificationItem,
  normalizeNotificationItem,
  summarizeNotifications,
  type NotificationItem,
  type NotificationPublishInput,
  type NotificationSummary,
} from '../lib/notificationCenter';
import { NotificationClient, type NotificationHeaderBuilder } from '../lib/notificationClient';
import { ToastBanner } from './ToastBanner';

export type NotificationDismissListener = (dismissedIds: readonly string[]) => void;
export type NotificationPublishResult = 'ok' | 'dismissed' | 'failed';

export interface NotificationCenterContextValue {
  notifications: NotificationItem[];
  summary: NotificationSummary;
  panelOpen: boolean;
  setPanelOpen: React.Dispatch<React.SetStateAction<boolean>>;
  refresh: () => Promise<void>;
  toast: (message: string) => void;
  dismissToast: () => void;
  publish: (input: NotificationPublishInput) => Promise<NotificationPublishResult>;
  remove: (id: string) => Promise<void>;
  dismiss: (id: string) => Promise<boolean>;
  clearFinished: () => Promise<number>;
  cancelHubDownload: (operationId: string) => Promise<boolean>;
  registerDismissListener: (listener: NotificationDismissListener) => () => void;
  toastBannerId?: string;
  toastMessage: string | null;
  toastKey: number;
}

const NOOP_SUMMARY: NotificationSummary = {
  totalCount: 0,
  badgeText: '',
  activeCount: 0,
  hasError: false,
  badgeTone: 'primary',
  hasClearable: false,
};

const NotificationCenterContext = createContext<NotificationCenterContextValue | null>(null);

export interface NotificationCenterProviderProps {
  ownerPluginId: string;
  ownerLabel: string;
  hubBasePrefix?: string | null;
  assetBase?: string | null;
  getHeaders?: NotificationHeaderBuilder;
  onAuthExpired?: (message: string) => void;
  toastElementId?: string;
  registerGlobalToast?: boolean;
  renderToast?: boolean;
  pollSuspended?: boolean;
  children: React.ReactNode;
}

export const NotificationCenterProvider: React.FC<NotificationCenterProviderProps> = ({
  ownerPluginId,
  ownerLabel,
  hubBasePrefix,
  assetBase,
  getHeaders,
  onAuthExpired,
  toastElementId,
  registerGlobalToast = false,
  renderToast = true,
  pollSuspended = false,
  children,
}) => {
  const tabIdRef = useRef<string>(
    `tab-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`,
  );
  const clientRef = useRef<NotificationClient | null>(null);
  if (clientRef.current === null) {
    clientRef.current = new NotificationClient({
      hubBasePrefix,
      assetBase,
      getHeaders,
      onAuthExpired,
    });
  }
  clientRef.current.configure({
    hubBasePrefix,
    assetBase,
    getHeaders,
    onAuthExpired,
  });

  const [notifications, setNotifications] = useState<NotificationItem[]>([]);
  const notificationsRef = useRef<NotificationItem[]>(notifications);
  notificationsRef.current = notifications;

  const [panelOpen, setPanelOpen] = useState<boolean>(false);
  const [toastState, setToastState] = useState<{ message: string | null; key: number }>({
    message: null,
    key: 0,
  });
  const toastTimerRef = useRef<number | null>(null);
  const publishedActiveIdsRef = useRef<Set<string>>(new Set());
  const locallyDismissedIdsRef = useRef<Set<string>>(new Set());
  const dismissListenersRef = useRef<Set<NotificationDismissListener>>(new Set());
  const broadcastRef = useRef<ReturnType<typeof createNotificationBroadcastChannel>>(null);
  const mountedRef = useRef<boolean>(true);
  const syncSeqRef = useRef<number>(0);
  const pollSuspendedRef = useRef<boolean>(pollSuspended);
  pollSuspendedRef.current = pollSuspended;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const dismissToast = useCallback(() => {
    if (toastTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(toastTimerRef.current);
      toastTimerRef.current = null;
    }
    setToastState((prev) => (prev.message === null ? prev : { ...prev, message: null }));
  }, []);

  const toast = useCallback((message: string) => {
    const clean = String(message ?? '').trim();
    if (!clean) {
      return;
    }
    if (typeof window !== 'undefined') {
      if (toastTimerRef.current !== null) {
        window.clearTimeout(toastTimerRef.current);
      }
      const win = window as unknown as { __hgToastTimer?: number };
      if (win.__hgToastTimer !== undefined) {
        window.clearTimeout(win.__hgToastTimer);
      }
      const timerId = window.setTimeout(() => {
        if (mountedRef.current) {
          setToastState((prev) => (prev.message === null ? prev : { ...prev, message: null }));
        }
        toastTimerRef.current = null;
        win.__hgToastTimer = undefined;
      }, TOAST_AUTO_DISMISS_MS);
      toastTimerRef.current = timerId;
      win.__hgToastTimer = timerId;
    }
    setToastState((prev) => ({ message: clean, key: prev.key + 1 }));
  }, []);

  useEffect(() => {
    if (!registerGlobalToast || typeof window === 'undefined') {
      return;
    }
    const win = window as unknown as { __hgShowToast?: (msg: string) => void };
    win.__hgShowToast = toast;
    return () => {
      if (win.__hgShowToast === toast) {
        delete win.__hgShowToast;
      }
    };
  }, [registerGlobalToast, toast]);

  useEffect(
    () => () => {
      if (toastTimerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(toastTimerRef.current);
      }
    },
    [],
  );

  const notifyDismissListeners = useCallback((ids: readonly string[]) => {
    if (ids.length === 0) {
      return;
    }
    for (const listener of dismissListenersRef.current) {
      try {
        listener(ids);
      } catch {
        // Ignore individual listener errors
      }
    }
  }, []);

  const refresh = useCallback(async () => {
    if (pollSuspendedRef.current || !clientRef.current) {
      return;
    }
    const seq = ++syncSeqRef.current;
    const res = await clientRef.current.fetchList();
    if (!mountedRef.current || seq !== syncSeqRef.current) {
      return;
    }
    if (res.ok && res.notifications) {
      setNotifications(res.notifications);
    }
  }, []);

  useEffect(() => {
    const channel = createNotificationBroadcastChannel(tabIdRef.current);
    broadcastRef.current = channel;
    if (!channel) {
      return;
    }
    const unsubscribe = channel.subscribe((event) => {
      if (event.type === 'dismiss' && event.ids && event.ids.length > 0) {
        for (const id of event.ids) {
          locallyDismissedIdsRef.current.add(id);
        }
        notifyDismissListeners(event.ids);
      }
      void refresh();
    });
    return () => {
      unsubscribe();
      channel.close();
      if (broadcastRef.current === channel) {
        broadcastRef.current = null;
      }
    };
  }, [notifyDismissListeners, refresh]);

  const hasActiveNotifications = useMemo(
    () => notifications.some((item) => isNotificationActive(item)),
    [notifications],
  );

  useEffect(() => {
    if (pollSuspended) {
      setNotifications([]);
      return;
    }
    void refresh();
  }, [hubBasePrefix, assetBase, pollSuspended, refresh]);

  useEffect(() => {
    if (pollSuspended || typeof window === 'undefined') {
      return;
    }
    const intervalMs = hasActiveNotifications
      ? NOTIFICATION_ACTIVE_POLL_MS
      : NOTIFICATION_IDLE_POLL_MS;
    let cancelled = false;
    let timerId: number | null = null;

    const schedule = () => {
      if (cancelled) {
        return;
      }
      timerId = window.setTimeout(async () => {
        if (cancelled) {
          return;
        }
        if (typeof document === 'undefined' || document.visibilityState !== 'hidden') {
          await refresh();
        }
        schedule();
      }, intervalMs);
    };
    schedule();

    const handleVisibilityOrFocus = () => {
      if (typeof document === 'undefined' || document.visibilityState !== 'hidden') {
        void refresh();
      }
    };
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', handleVisibilityOrFocus);
    }
    window.addEventListener('focus', handleVisibilityOrFocus);

    return () => {
      cancelled = true;
      if (timerId !== null) {
        window.clearTimeout(timerId);
      }
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', handleVisibilityOrFocus);
      }
      window.removeEventListener('focus', handleVisibilityOrFocus);
    };
  }, [hasActiveNotifications, pollSuspended, refresh]);

  useEffect(() => {
    if (pollSuspended || typeof window === 'undefined') {
      return;
    }
    const timer = window.setInterval(() => {
      const ids = Array.from(publishedActiveIdsRef.current);
      if (ids.length === 0 || !clientRef.current) {
        return;
      }
      for (const id of ids) {
        void clientRef.current.heartbeat(id, ownerPluginId);
      }
    }, NOTIFICATION_HEARTBEAT_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [ownerPluginId, pollSuspended]);

  const publish = useCallback(
    async (input: NotificationPublishInput): Promise<NotificationPublishResult> => {
      const effectiveOwner = input.ownerPluginId ?? ownerPluginId;
      const effectiveOwnerLabel = input.ownerLabel ?? ownerLabel;
      const isActive = isNotificationActive({ status: input.status });

      if (!isActive && locallyDismissedIdsRef.current.has(input.id)) {
        return 'dismissed';
      }

      const wasActive = publishedActiveIdsRef.current.has(input.id);
      if (isActive) {
        locallyDismissedIdsRef.current.delete(input.id);
        publishedActiveIdsRef.current.add(input.id);
      } else {
        publishedActiveIdsRef.current.delete(input.id);
      }

      if (isActive || wasActive) {
        const nowMs = Date.now();
        const optimistic = normalizeNotificationItem({
          ...input,
          ownerPluginId: effectiveOwner,
          ownerLabel: effectiveOwnerLabel,
          createdAtMs: nowMs,
          updatedAtMs: nowMs,
          finishedAtMs: isActive ? null : nowMs,
        });
        if (optimistic) {
          syncSeqRef.current += 1;
          setNotifications((prev) => mergeNotificationItem(prev, optimistic));
        }
      }

      if (!clientRef.current) {
        return 'failed';
      }
      const res = await clientRef.current.upsert({
        ...input,
        ownerPluginId: effectiveOwner,
        ownerLabel: effectiveOwnerLabel,
      });
      if (!mountedRef.current) {
        return res.ok ? 'ok' : 'failed';
      }
      if (res.ok && res.notifications) {
        syncSeqRef.current += 1;
        setNotifications(res.notifications);
        broadcastRef.current?.post({ type: 'sync' });
        return res.notifications.some((item) => item.id === input.id) ? 'ok' : 'dismissed';
      }
      return res.ok ? 'ok' : 'failed';
    },
    [ownerLabel, ownerPluginId],
  );

  const remove = useCallback(
    async (id: string) => {
      publishedActiveIdsRef.current.delete(id);
      locallyDismissedIdsRef.current.delete(id);
      syncSeqRef.current += 1;
      setNotifications((prev) => prev.filter((item) => item.id !== id));
      if (!clientRef.current) {
        return;
      }
      const res = await clientRef.current.remove(id, ownerPluginId);
      if (!mountedRef.current) {
        return;
      }
      if (res.ok && res.notifications) {
        syncSeqRef.current += 1;
        setNotifications(res.notifications);
        broadcastRef.current?.post({ type: 'sync' });
      }
    },
    [ownerPluginId],
  );

  const dismiss = useCallback(
    async (id: string): Promise<boolean> => {
      const target = notificationsRef.current.find((item) => item.id === id);
      if (target && isNotificationActive(target)) {
        return false;
      }
      const prevNotifications = notificationsRef.current;
      locallyDismissedIdsRef.current.add(id);
      syncSeqRef.current += 1;
      setNotifications((prev) => prev.filter((item) => item.id !== id));

      if (!clientRef.current) {
        notifyDismissListeners([id]);
        return true;
      }
      const res = await clientRef.current.dismiss({ id });
      if (!mountedRef.current) {
        return Boolean(res.ok);
      }
      if (!res.ok) {
        locallyDismissedIdsRef.current.delete(id);
        syncSeqRef.current += 1;
        setNotifications(prevNotifications);
        toast(
          res.error ||
            (res.conflict ? '进行中的通知暂不可清除' : '清除通知失败，请稍后重试'),
        );
        await refresh();
        return false;
      }
      if (res.notifications) {
        syncSeqRef.current += 1;
        setNotifications(res.notifications);
      }
      notifyDismissListeners([id]);
      broadcastRef.current?.post({ type: 'dismiss', ids: [id] });
      return true;
    },
    [notifyDismissListeners, refresh, toast],
  );

  const clearFinished = useCallback(async (): Promise<number> => {
    const prevNotifications = notificationsRef.current;
    const clearableIds = prevNotifications
      .filter((item) => !isNotificationActive(item))
      .map((item) => item.id);
    if (clearableIds.length === 0) {
      return 0;
    }
    for (const id of clearableIds) {
      locallyDismissedIdsRef.current.add(id);
    }
    syncSeqRef.current += 1;
    setNotifications((prev) => prev.filter((item) => isNotificationActive(item)));

    if (!clientRef.current) {
      notifyDismissListeners(clearableIds);
      return clearableIds.length;
    }
    const res = await clientRef.current.dismiss({ clearFinished: true });
    if (!mountedRef.current) {
      return res.ok ? (res.dismissedCount ?? clearableIds.length) : 0;
    }
    if (!res.ok) {
      for (const id of clearableIds) {
        locallyDismissedIdsRef.current.delete(id);
      }
      syncSeqRef.current += 1;
      setNotifications(prevNotifications);
      toast(res.error || '清空已结束通知失败，请稍后重试');
      await refresh();
      return 0;
    }
    if (res.notifications) {
      syncSeqRef.current += 1;
      setNotifications(res.notifications);
    }
    notifyDismissListeners(clearableIds);
    broadcastRef.current?.post({ type: 'dismiss', ids: clearableIds });
    return res.dismissedCount ?? clearableIds.length;
  }, [notifyDismissListeners, refresh, toast]);

  const cancelHubDownload = useCallback(
    async (operationId: string): Promise<boolean> => {
      if (!clientRef.current) {
        return false;
      }
      const res = await clientRef.current.cancelHubDownload(operationId);
      if (!mountedRef.current) {
        return res.ok;
      }
      if (!res.ok) {
        toast(res.error || '取消下载失败');
        return false;
      }
      toast('已取消安装');
      await refresh();
      broadcastRef.current?.post({ type: 'sync' });
      return true;
    },
    [refresh, toast],
  );

  const registerDismissListener = useCallback((listener: NotificationDismissListener) => {
    dismissListenersRef.current.add(listener);
    return () => {
      dismissListenersRef.current.delete(listener);
    };
  }, []);

  const summary = useMemo(() => summarizeNotifications(notifications), [notifications]);

  const value = useMemo<NotificationCenterContextValue>(
    () => ({
      notifications,
      summary,
      panelOpen,
      setPanelOpen,
      refresh,
      toast,
      dismissToast,
      publish,
      remove,
      dismiss,
      clearFinished,
      cancelHubDownload,
      registerDismissListener,
      toastBannerId: toastElementId,
      toastMessage: toastState.message,
      toastKey: toastState.key,
    }),
    [
      cancelHubDownload,
      clearFinished,
      dismiss,
      dismissToast,
      notifications,
      panelOpen,
      publish,
      refresh,
      registerDismissListener,
      remove,
      summary,
      toast,
      toastElementId,
      toastState.key,
      toastState.message,
    ],
  );

  return (
    <NotificationCenterContext.Provider value={value}>
      {children}
      {renderToast ? (
        <ToastBanner
          id={toastElementId}
          message={toastState.message}
          toastKey={toastState.key}
          onDismiss={dismissToast}
        />
      ) : null}
    </NotificationCenterContext.Provider>
  );
};

export const NotificationToastHost: React.FC<{ id?: string }> = ({ id }) => {
  const ctx = useContext(NotificationCenterContext);
  if (!ctx) {
    return null;
  }
  return (
    <ToastBanner
      id={id ?? ctx.toastBannerId}
      message={ctx.toastMessage}
      toastKey={ctx.toastKey}
      onDismiss={ctx.dismissToast}
    />
  );
};

export function useNotificationCenter(): NotificationCenterContextValue {
  const ctx = useContext(NotificationCenterContext);
  if (ctx) {
    return ctx;
  }
  return {
    notifications: [],
    summary: NOOP_SUMMARY,
    panelOpen: false,
    setPanelOpen: () => {},
    refresh: async () => {},
    toast: () => {},
    dismissToast: () => {},
    publish: async () => 'failed',
    remove: async () => {},
    dismiss: async () => false,
    clearFinished: async () => 0,
    cancelHubDownload: async () => false,
    registerDismissListener: () => () => {},
    toastMessage: null,
    toastKey: 0,
  };
}

export function useToast(): (message: string) => void {
  return useNotificationCenter().toast;
}
