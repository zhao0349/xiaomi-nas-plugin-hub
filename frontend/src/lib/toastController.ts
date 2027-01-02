export const TOAST_AUTO_DISMISS_MS = 5000;

export type ToastTone = 'info' | 'success' | 'warn' | 'error';

export type LiveAnnouncementPoliteness = 'polite' | 'assertive';

export interface ToastOptions {
  tone?: ToastTone;
  durationMs?: number;
}

export function getToastAnnouncementPoliteness(tone: ToastTone): LiveAnnouncementPoliteness {
  return tone === 'warn' || tone === 'error' ? 'assertive' : 'polite';
}

export function resolveToastDurationMs(options?: ToastOptions): number {
  const custom = options?.durationMs;
  if (typeof custom === 'number' && Number.isFinite(custom) && custom > 0) {
    return custom;
  }
  return TOAST_AUTO_DISMISS_MS;
}

export type ToastPauseReason = 'hover' | 'focus' | 'hidden';

export interface ToastAutoDismissControllerOptions {
  onExpire: () => void;
  scheduleTimer: (fn: () => void, delayMs: number) => number;
  clearTimer: (id: number) => void;
  now?: () => number;
  initiallyHidden?: boolean;
}

export class ToastAutoDismissController {
  private readonly onExpire: () => void;
  private readonly scheduleTimer: (fn: () => void, delayMs: number) => number;
  private readonly clearTimer: (id: number) => void;
  private readonly now: () => number;

  private active = false;
  private remainingMs = 0;
  private startedAtMs: number | null = null;
  private timerId: number | null = null;
  private hovered = false;
  private focused = false;
  private hidden: boolean;

  constructor(opts: ToastAutoDismissControllerOptions) {
    this.onExpire = opts.onExpire;
    this.scheduleTimer = opts.scheduleTimer;
    this.clearTimer = opts.clearTimer;
    this.now = opts.now ?? (() => Date.now());
    this.hidden = Boolean(opts.initiallyHidden);
  }

  isPaused(): boolean {
    return this.hovered || this.focused || this.hidden;
  }

  getRemainingMs(): number {
    if (!this.active) {
      return 0;
    }
    if (this.timerId !== null && this.startedAtMs !== null) {
      const elapsed = Math.max(0, this.now() - this.startedAtMs);
      return Math.max(0, this.remainingMs - elapsed);
    }
    return this.remainingMs;
  }

  private clearActiveTimer(): void {
    if (this.timerId !== null) {
      this.clearTimer(this.timerId);
      this.timerId = null;
    }
    this.startedAtMs = null;
  }

  private armTimer(): void {
    if (!this.active || this.isPaused() || this.timerId !== null) {
      return;
    }
    const delay = Math.max(0, this.remainingMs);
    this.startedAtMs = this.now();
    this.timerId = this.scheduleTimer(() => {
      this.timerId = null;
      this.startedAtMs = null;
      this.active = false;
      this.remainingMs = 0;
      this.hovered = false;
      this.focused = false;
      this.onExpire();
    }, delay);
  }

  start(durationMs: number): void {
    this.clearActiveTimer();
    this.active = true;
    this.hovered = false;
    this.focused = false;
    this.remainingMs = Math.max(0, durationMs);
    if (!this.isPaused()) {
      this.armTimer();
    }
  }

  setPausedReason(reason: ToastPauseReason, value: boolean): void {
    if (reason === 'hover') {
      this.hovered = value;
    } else if (reason === 'focus') {
      this.focused = value;
    } else {
      this.hidden = value;
    }

    if (!this.active) {
      return;
    }

    if (this.isPaused()) {
      if (this.timerId !== null && this.startedAtMs !== null) {
        const elapsed = Math.max(0, this.now() - this.startedAtMs);
        this.remainingMs = Math.max(0, this.remainingMs - elapsed);
        this.clearActiveTimer();
      }
      return;
    }

    if (this.timerId === null) {
      this.armTimer();
    }
  }

  stop(): void {
    this.clearActiveTimer();
    this.active = false;
    this.remainingMs = 0;
    this.hovered = false;
    this.focused = false;
  }
}

export type ToastHandler = (message: string, options?: ToastOptions) => void;

export interface GlobalToastHost {
  __hgShowToast?: ToastHandler;
}

const globalToastStacks = new WeakMap<GlobalToastHost, Array<ToastHandler>>();

/** Bind a global Toast callback onto `target`, restoring the previous live callback on unbind. */
export function bindGlobalToastHandler(
  target: GlobalToastHost | null | undefined,
  handler: ToastHandler,
): () => void {
  if (!target) {
    return () => {};
  }
  let stack = globalToastStacks.get(target);
  if (!stack) {
    stack = [];
    globalToastStacks.set(target, stack);
  }
  stack.push(handler);
  target.__hgShowToast = handler;
  let active = true;
  return () => {
    if (!active) {
      return;
    }
    active = false;
    const currentStack = globalToastStacks.get(target);
    if (!currentStack) {
      if (target.__hgShowToast === handler) {
        delete target.__hgShowToast;
      }
      return;
    }
    const idx = currentStack.lastIndexOf(handler);
    if (idx !== -1) {
      currentStack.splice(idx, 1);
    }
    if (currentStack.length > 0) {
      target.__hgShowToast = currentStack[currentStack.length - 1];
    } else {
      globalToastStacks.delete(target);
      if (target.__hgShowToast === handler) {
        delete target.__hgShowToast;
      }
    }
  };
}
