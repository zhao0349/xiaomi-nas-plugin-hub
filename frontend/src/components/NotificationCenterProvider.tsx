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
  NotificationSyncController,
  TOAST_AUTO_DISMISS_MS,
  bindGlobalToastHandler,
  createNotificationBroadcastChannel,
  isNotificationActive,
  summarizeNotifications,
  type GlobalToastHost,
  type NotificationItem,
  type NotificationPublishInput,
  type NotificationPublishResult,
  type NotificationSummary,
  type ToastOptions,
  type ToastTone,
} from '../lib/notificationCenter';
import { NotificationClient, type NotificationHeaderBuilder } from '../lib/notificationClient';
import { ToastBanner } from './ToastBanner';

export type { NotificationPublishResult, ToastOptions, ToastTone };

export interface NotificationCenterContextValue {
  notifications: NotificationItem[];
  summary: NotificationSummary;
  panelOpen: boolean;
  setPanelOpen: React.Dispatch<React.SetStateAction<boolean>>;
  refresh: () => Promise<void>;
  toast: (message: string, options?: ToastOptions) => void;
  announce: (message: string) => void;
  dismissToast: () => void;
  publish: (input: NotificationPublishInput) => Promise<NotificationPublishResult>;
  remove: (id: string) => Promise<void>;
  dismiss: (id: string) => Promise<boolean>;
  clearFinished: () => Promise<number>;
  cancelHubDownload: (operationId: string) => Promise<boolean>;
  cancelHubBatchUpdate: () => Promise<boolean>;
  toastBannerId?: string;
  toastMessage: string | null;
  toastTone: ToastTone;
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
  const [panelOpen, setPanelOpen] = useState<boolean>(false);
  const [toastState, setToastState] = useState<{
    message: string | null;
    tone: ToastTone;
    key: number;
  }>({
    message: null,
    tone: 'info',
    key: 0,
  });
  const [liveAnnouncement, setLiveAnnouncement] = useState<string>('');
  const liveAnnouncementRef = useRef<string>('');
  const liveAnnounceTimerRef = useRef<number | null>(null);
  const toastTimerRef = useRef<number | null>(null);
  const broadcastRef = useRef<ReturnType<typeof createNotificationBroadcastChannel>>(null);
  const mountedRef = useRef<boolean>(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (liveAnnounceTimerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(liveAnnounceTimerRef.current);
        liveAnnounceTimerRef.current = null;
      }
    };
  }, []);

  const announce = useCallback((message: string) => {
    const clean = String(message ?? '').trim();
    if (!clean) {
      return;
    }
    if (liveAnnounceTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(liveAnnounceTimerRef.current);
      liveAnnounceTimerRef.current = null;
    }
    if (liveAnnouncementRef.current === clean && typeof window !== 'undefined') {
      liveAnnouncementRef.current = '';
      setLiveAnnouncement('');
      liveAnnounceTimerRef.current = window.setTimeout(() => {
        liveAnnounceTimerRef.current = null;
        if (mountedRef.current) {
          liveAnnouncementRef.current = clean;
          setLiveAnnouncement(clean);
        }
      }, 24);
      return;
    }
    liveAnnouncementRef.current = clean;
    setLiveAnnouncement(clean);
  }, []);

  const dismissToast = useCallback(() => {
    if (toastTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(toastTimerRef.current);
      toastTimerRef.current = null;
    }
    setToastState((prev) => (prev.message === null ? prev : { ...prev, message: null }));
  }, []);

  const toast = useCallback((message: string, options?: ToastOptions) => {
    const clean = String(message ?? '').trim();
    if (!clean) {
      return;
    }
    const tone: ToastTone = options?.tone ?? 'info';
    announce(clean);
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
    setToastState((prev) => ({ message: clean, tone, key: prev.key + 1 }));
  }, [announce]);

  useEffect(() => {
    if (!registerGlobalToast || typeof window === 'undefined') {
      return;
    }
    return bindGlobalToastHandler(window as unknown as GlobalToastHost, toast);
  }, [registerGlobalToast, toast]);

  useEffect(
    () => () => {
      if (toastTimerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(toastTimerRef.current);
      }
    },
    [],
  );

  const controllerRef = useRef<NotificationSyncController | null>(null);
  if (controllerRef.current === null) {
    controllerRef.current = new NotificationSyncController({
      ownerPluginId,
      ownerLabel,
      client: clientRef.current,
      onNotificationsChange: (items) => {
        if (mountedRef.current) {
          setNotifications(items);
        }
      },
      onAnnounce: (msg) => {
        if (mountedRef.current) {
          announce(msg);
        }
      },
      onToast: (msg) => {
        if (mountedRef.current) {
          toast(msg);
        }
      },
      onBroadcast: (event) => {
        broadcastRef.current?.post(event);
      },
    });
  }
  const controller = controllerRef.current;
  controller.configure({
    ownerPluginId,
    ownerLabel,
    suspended: pollSuspended,
  });

  const refresh = useCallback(() => controller.refresh(), [controller]);

  useEffect(() => {
    const channel = createNotificationBroadcastChannel(tabIdRef.current);
    broadcastRef.current = channel;
    if (!channel) {
      return;
    }
    const unsubscribe = channel.subscribe((event) => {
      if (event.type === 'dismiss' && event.ids && event.ids.length > 0) {
        controller.applyExternalDismiss(event.ids);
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
  }, [controller, refresh]);

  const hasActiveNotifications = useMemo(
    () => notifications.some((item) => isNotificationActive(item)),
    [notifications],
  );

  useEffect(() => {
    if (pollSuspended) {
      controller.clearNotifications();
      return;
    }
    controller.resetAnnouncementBaseline();
    void refresh();
  }, [assetBase, controller, hubBasePrefix, pollSuspended, refresh]);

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
      void controller.runHeartbeats();
    }, NOTIFICATION_HEARTBEAT_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [controller, pollSuspended]);

  const publish = useCallback(
    (input: NotificationPublishInput) => controller.publish(input),
    [controller],
  );

  const remove = useCallback((id: string) => controller.remove(id), [controller]);

  const dismiss = useCallback((id: string) => controller.dismiss(id), [controller]);

  const clearFinished = useCallback(() => controller.clearFinished(), [controller]);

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
        toast(res.error || '取消下载失败', { tone: 'error' });
        return false;
      }
      toast('已取消安装');
      await refresh();
      broadcastRef.current?.post({ type: 'sync' });
      return true;
    },
    [refresh, toast],
  );

  const cancelHubBatchUpdate = useCallback(async (): Promise<boolean> => {
    if (!clientRef.current) {
      return false;
    }
    const res = await clientRef.current.cancelHubBatchUpdate();
    if (!mountedRef.current) {
      return res.ok;
    }
    if (!res.ok) {
      toast(res.error || '取消批量更新失败', { tone: 'error' });
      return false;
    }
    toast('已请求取消剩余批量更新');
    await refresh();
    broadcastRef.current?.post({ type: 'sync' });
    return true;
  }, [refresh, toast]);

  const summary = useMemo(() => summarizeNotifications(notifications), [notifications]);

  const value = useMemo<NotificationCenterContextValue>(
    () => ({
      notifications,
      summary,
      panelOpen,
      setPanelOpen,
      refresh,
      toast,
      announce,
      dismissToast,
      publish,
      remove,
      dismiss,
      clearFinished,
      cancelHubDownload,
      cancelHubBatchUpdate,
      toastBannerId: toastElementId,
      toastMessage: toastState.message,
      toastTone: toastState.tone,
      toastKey: toastState.key,
    }),
    [
      announce,
      cancelHubBatchUpdate,
      cancelHubDownload,
      clearFinished,
      dismiss,
      dismissToast,
      notifications,
      panelOpen,
      publish,
      refresh,
      remove,
      summary,
      toast,
      toastElementId,
      toastState.key,
      toastState.message,
      toastState.tone,
    ],
  );

  return (
    <NotificationCenterContext.Provider value={value}>
      {children}
      <div
        className="hg-sr-only"
        role="status"
        aria-live="polite"
        aria-atomic="true"
        data-testid="hg-live-announcer"
      >
        {liveAnnouncement}
      </div>
      {renderToast ? (
        <ToastBanner
          id={toastElementId}
          message={toastState.message}
          toastKey={toastState.key}
          tone={toastState.tone}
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
      tone={ctx.toastTone}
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
    announce: () => {},
    dismissToast: () => {},
    publish: async () => 'failed',
    remove: async () => {},
    dismiss: async () => false,
    clearFinished: async () => 0,
    cancelHubDownload: async () => false,
    cancelHubBatchUpdate: async () => false,
    toastMessage: null,
    toastTone: 'info',
    toastKey: 0,
  };
}

export function useToast(): (message: string, options?: ToastOptions) => void {
  return useNotificationCenter().toast;
}
