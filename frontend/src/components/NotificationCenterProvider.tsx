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
  ToastAutoDismissController,
  bindGlobalToastHandler,
  createNotificationBroadcastChannel,
  getToastAnnouncementPoliteness,
  isNotificationActive,
  isToastPersistent,
  readKeepToastsOpenPreference,
  resolveToastDurationMs,
  summarizeNotifications,
  writeKeepToastsOpenPreference,
  type GlobalToastHost,
  type LiveAnnouncementPoliteness,
  type NotificationItem,
  type NotificationPublishInput,
  type NotificationPublishResult,
  type NotificationSummary,
  type ToastOptions,
  type ToastTone,
} from '../lib/notificationCenter';
import { NotificationClient, type NotificationHeaderBuilder } from '../lib/notificationClient';
import { ToastBanner } from './ToastBanner';

export type { LiveAnnouncementPoliteness, NotificationPublishResult, ToastOptions, ToastTone };

export interface NotificationCenterContextValue {
  notifications: NotificationItem[];
  summary: NotificationSummary;
  panelOpen: boolean;
  setPanelOpen: React.Dispatch<React.SetStateAction<boolean>>;
  refresh: () => Promise<void>;
  toast: (message: string, options?: ToastOptions) => void;
  announce: (message: string, politeness?: LiveAnnouncementPoliteness) => void;
  dismissToast: () => void;
  keepToastsOpen: boolean;
  setKeepToastsOpen: (next: boolean) => void;
  setToastHoverPaused: (paused: boolean) => void;
  setToastFocusPaused: (paused: boolean) => void;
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
  const [politeAnnouncement, setPoliteAnnouncement] = useState<string>('');
  const [assertiveAnnouncement, setAssertiveAnnouncement] = useState<string>('');
  const [keepToastsOpen, setKeepToastsOpenState] = useState<boolean>(() =>
    readKeepToastsOpenPreference(typeof window !== 'undefined' ? window.localStorage : null),
  );
  const keepToastsOpenRef = useRef<boolean>(keepToastsOpen);
  const politeAnnouncementRef = useRef<string>('');
  const assertiveAnnouncementRef = useRef<string>('');
  const politeAnnounceTimerRef = useRef<number | null>(null);
  const assertiveAnnounceTimerRef = useRef<number | null>(null);
  const toastControllerRef = useRef<ToastAutoDismissController | null>(null);
  const broadcastRef = useRef<ReturnType<typeof createNotificationBroadcastChannel>>(null);
  const mountedRef = useRef<boolean>(true);

  if (toastControllerRef.current === null) {
    toastControllerRef.current = new ToastAutoDismissController({
      initiallyHidden: typeof document !== 'undefined' && document.visibilityState === 'hidden',
      scheduleTimer: (fn, delayMs) => {
        if (typeof window === 'undefined') {
          return 0;
        }
        const win = window as unknown as { __hgToastTimer?: number };
        if (win.__hgToastTimer !== undefined) {
          window.clearTimeout(win.__hgToastTimer);
        }
        const timerId = window.setTimeout(() => {
          win.__hgToastTimer = undefined;
          fn();
        }, delayMs);
        win.__hgToastTimer = timerId;
        return timerId;
      },
      clearTimer: (id) => {
        if (typeof window === 'undefined') {
          return;
        }
        window.clearTimeout(id);
        const win = window as unknown as { __hgToastTimer?: number };
        if (win.__hgToastTimer === id) {
          win.__hgToastTimer = undefined;
        }
      },
      onExpire: () => {
        if (mountedRef.current) {
          setToastState((prev) => (prev.message === null ? prev : { ...prev, message: null }));
        }
      },
    });
  }

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (typeof window !== 'undefined') {
        if (politeAnnounceTimerRef.current !== null) {
          window.clearTimeout(politeAnnounceTimerRef.current);
          politeAnnounceTimerRef.current = null;
        }
        if (assertiveAnnounceTimerRef.current !== null) {
          window.clearTimeout(assertiveAnnounceTimerRef.current);
          assertiveAnnounceTimerRef.current = null;
        }
      }
      toastControllerRef.current?.stop();
    };
  }, []);

  useEffect(() => {
    if (typeof document === 'undefined') {
      return;
    }
    const handleVisibilityChange = () => {
      toastControllerRef.current?.setPausedReason('hidden', document.visibilityState === 'hidden');
    };
    handleVisibilityChange();
    document.addEventListener('visibilitychange', handleVisibilityChange);
    return () => {
      document.removeEventListener('visibilitychange', handleVisibilityChange);
    };
  }, []);

  const announce = useCallback(
    (message: string, politeness: LiveAnnouncementPoliteness = 'polite') => {
      const clean = String(message ?? '').trim();
      if (!clean) {
        return;
      }
      const isAssertive = politeness === 'assertive';
      const valueRef = isAssertive ? assertiveAnnouncementRef : politeAnnouncementRef;
      const timerRef = isAssertive ? assertiveAnnounceTimerRef : politeAnnounceTimerRef;
      const setAnnouncement = isAssertive ? setAssertiveAnnouncement : setPoliteAnnouncement;

      if (timerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
      if (valueRef.current === clean && typeof window !== 'undefined') {
        valueRef.current = '';
        setAnnouncement('');
        timerRef.current = window.setTimeout(() => {
          timerRef.current = null;
          if (mountedRef.current) {
            valueRef.current = clean;
            setAnnouncement(clean);
          }
        }, 24);
        return;
      }
      valueRef.current = clean;
      setAnnouncement(clean);
    },
    [],
  );

  const setKeepToastsOpen = useCallback((next: boolean) => {
    keepToastsOpenRef.current = next;
    setKeepToastsOpenState(next);
    writeKeepToastsOpenPreference(
      next,
      typeof window !== 'undefined' ? window.localStorage : null,
    );
    if (next) {
      toastControllerRef.current?.setPersistent(true);
    }
  }, []);

  const setToastHoverPaused = useCallback((paused: boolean) => {
    toastControllerRef.current?.setPausedReason('hover', paused);
  }, []);

  const setToastFocusPaused = useCallback((paused: boolean) => {
    toastControllerRef.current?.setPausedReason('focus', paused);
  }, []);

  const dismissToast = useCallback(() => {
    toastControllerRef.current?.stop();
    setToastState((prev) => (prev.message === null ? prev : { ...prev, message: null }));
  }, []);

  const toast = useCallback(
    (message: string, options?: ToastOptions) => {
      const clean = String(message ?? '').trim();
      if (!clean) {
        return;
      }
      const tone: ToastTone = options?.tone ?? 'info';
      const politeness = getToastAnnouncementPoliteness(tone);
      announce(clean, politeness);
      const persistent = isToastPersistent(tone, options, keepToastsOpenRef.current);
      const durationMs = resolveToastDurationMs(options);
      toastControllerRef.current?.start(durationMs, persistent);
      setToastState((prev) => ({ message: clean, tone, key: prev.key + 1 }));
    },
    [announce],
  );

  useEffect(() => {
    if (!registerGlobalToast || typeof window === 'undefined') {
      return;
    }
    return bindGlobalToastHandler(window as unknown as GlobalToastHost, toast);
  }, [registerGlobalToast, toast]);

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
          announce(msg, 'polite');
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
      keepToastsOpen,
      setKeepToastsOpen,
      setToastHoverPaused,
      setToastFocusPaused,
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
      keepToastsOpen,
      notifications,
      panelOpen,
      publish,
      refresh,
      remove,
      setKeepToastsOpen,
      setToastFocusPaused,
      setToastHoverPaused,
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
        {politeAnnouncement}
      </div>
      <div
        className="hg-sr-only"
        role="alert"
        aria-live="assertive"
        aria-atomic="true"
        data-testid="hg-live-announcer-assertive"
      >
        {assertiveAnnouncement}
      </div>
      {renderToast ? (
        <ToastBanner
          id={toastElementId}
          message={toastState.message}
          toastKey={toastState.key}
          tone={toastState.tone}
          onDismiss={dismissToast}
          onHoverChange={setToastHoverPaused}
          onFocusChange={setToastFocusPaused}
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
      onHoverChange={ctx.setToastHoverPaused}
      onFocusChange={ctx.setToastFocusPaused}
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
    keepToastsOpen: false,
    setKeepToastsOpen: () => {},
    setToastHoverPaused: () => {},
    setToastFocusPaused: () => {},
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
