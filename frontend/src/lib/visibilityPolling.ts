import { useEffect, useRef } from 'react';

export interface VisibilityPollingTimerAdapter {
  setTimeout: (callback: () => void, delayMs: number) => number;
  clearTimeout: (timerId: number) => void;
}

export interface VisibilityPollingDocumentAdapter {
  readonly hidden: boolean;
  addEventListener: (type: 'visibilitychange', listener: () => void) => void;
  removeEventListener: (type: 'visibilitychange', listener: () => void) => void;
}

export interface VisibilityPollerOptions {
  intervalMs: number;
  poll: (signal: AbortSignal) => Promise<boolean | void>;
  shouldSkip?: () => boolean;
  onControllerChange?: (controller: AbortController | null) => void;
  timer?: VisibilityPollingTimerAdapter | null;
  doc?: VisibilityPollingDocumentAdapter | null;
}

export interface VisibilityPoller {
  start: () => void;
  stop: () => void;
}

export interface UseVisibilityPollingOptions {
  enabled: boolean;
  intervalMs: number;
  poll: (signal: AbortSignal) => Promise<boolean | void>;
  shouldSkip?: () => boolean;
  onControllerChange?: (controller: AbortController | null) => void;
}

function resolveDefaultTimer(): VisibilityPollingTimerAdapter | null {
  if (typeof window === 'undefined') {
    return null;
  }
  return {
    setTimeout: (callback, delayMs) => window.setTimeout(callback, delayMs),
    clearTimeout: (timerId) => {
      window.clearTimeout(timerId);
    },
  };
}

function resolveDefaultDocument(): VisibilityPollingDocumentAdapter | null {
  if (typeof document === 'undefined') {
    return null;
  }
  return document;
}

export function createVisibilityPoller(options: VisibilityPollerOptions): VisibilityPoller {
  const { intervalMs, poll, shouldSkip, onControllerChange } = options;
  const timer = options.timer === undefined ? resolveDefaultTimer() : options.timer;
  const doc = options.doc === undefined ? resolveDefaultDocument() : options.doc;

  let started = false;
  let cancelled = false;
  let timerId: number | null = null;
  let activeController: AbortController | null = null;
  let refreshOnVisible = false;

  const clearScheduled = () => {
    if (timerId !== null) {
      timer?.clearTimeout(timerId);
      timerId = null;
    }
  };

  const scheduleNext = () => {
    clearScheduled();
    if (!timer || cancelled || doc?.hidden) {
      return;
    }
    timerId = timer.setTimeout(() => {
      void pollOnce();
    }, intervalMs);
  };

  const pollOnce = async () => {
    clearScheduled();
    if (cancelled || activeController || doc?.hidden) {
      return;
    }
    if (shouldSkip?.()) {
      scheduleNext();
      return;
    }
    const controller = new AbortController();
    activeController = controller;
    onControllerChange?.(controller);
    let shouldContinue = true;
    try {
      const result = await poll(controller.signal);
      if (cancelled || controller.signal.aborted) {
        return;
      }
      if (result === false) {
        shouldContinue = false;
      }
    } finally {
      if (activeController === controller) {
        activeController = null;
        onControllerChange?.(null);
      }
      if (!cancelled && shouldContinue) {
        if (refreshOnVisible) {
          refreshOnVisible = false;
          void pollOnce();
        } else {
          scheduleNext();
        }
      }
    }
  };

  const handleVisibilityChange = () => {
    if (cancelled || !doc) {
      return;
    }
    if (doc.hidden) {
      clearScheduled();
      activeController?.abort();
      return;
    }
    if (activeController) {
      refreshOnVisible = true;
    } else {
      void pollOnce();
    }
  };

  const start = () => {
    if (started || !timer) {
      return;
    }
    started = true;
    cancelled = false;
    refreshOnVisible = false;
    doc?.addEventListener('visibilitychange', handleVisibilityChange);
    if (!doc || !doc.hidden) {
      scheduleNext();
    }
  };

  const stop = () => {
    if (!started) {
      return;
    }
    started = false;
    cancelled = true;
    refreshOnVisible = false;
    clearScheduled();
    const controller = activeController;
    activeController = null;
    if (controller) {
      controller.abort();
      onControllerChange?.(null);
    }
    doc?.removeEventListener('visibilitychange', handleVisibilityChange);
  };

  return { start, stop };
}

export function useVisibilityPolling({
  enabled,
  intervalMs,
  poll,
  shouldSkip,
  onControllerChange,
}: UseVisibilityPollingOptions): void {
  const shouldSkipRef = useRef(shouldSkip);
  const onControllerChangeRef = useRef(onControllerChange);

  shouldSkipRef.current = shouldSkip;
  onControllerChangeRef.current = onControllerChange;

  useEffect(() => {
    if (!enabled || typeof window === 'undefined') {
      return;
    }
    const poller = createVisibilityPoller({
      intervalMs,
      poll,
      shouldSkip: () => shouldSkipRef.current?.() ?? false,
      onControllerChange: (controller) => {
        onControllerChangeRef.current?.(controller);
      },
    });
    poller.start();
    return () => {
      poller.stop();
    };
  }, [enabled, intervalMs, poll]);
}
