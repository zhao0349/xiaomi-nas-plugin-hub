import assert from 'node:assert/strict';
import test from 'node:test';
import {
  createVisibilityPoller,
  type VisibilityPollingDocumentAdapter,
  type VisibilityPollingTimerAdapter,
} from './visibilityPolling.ts';

interface ScheduledTimer {
  id: number;
  delayMs: number;
  callback: () => void;
}

function createMockTimer(): {
  adapter: VisibilityPollingTimerAdapter;
  pending: Map<number, ScheduledTimer>;
  clearedIds: number[];
  fireNext: () => boolean;
} {
  let nextId = 1;
  const pending = new Map<number, ScheduledTimer>();
  const clearedIds: number[] = [];

  const adapter: VisibilityPollingTimerAdapter = {
    setTimeout(callback, delayMs) {
      const id = nextId++;
      pending.set(id, { id, delayMs, callback });
      return id;
    },
    clearTimeout(timerId) {
      clearedIds.push(timerId);
      pending.delete(timerId);
    },
  };

  const fireNext = () => {
    const first = pending.values().next().value;
    if (!first) {
      return false;
    }
    pending.delete(first.id);
    first.callback();
    return true;
  };

  return { adapter, pending, clearedIds, fireNext };
}

function createMockDocument(initialHidden = false): {
  adapter: VisibilityPollingDocumentAdapter;
  listeners: Set<() => void>;
  setHidden: (hidden: boolean) => void;
} {
  let hidden = initialHidden;
  const listeners = new Set<() => void>();

  const adapter: VisibilityPollingDocumentAdapter = {
    get hidden() {
      return hidden;
    },
    addEventListener(_type, listener) {
      listeners.add(listener);
    },
    removeEventListener(_type, listener) {
      listeners.delete(listener);
    },
  };

  const setHidden = (nextHidden: boolean) => {
    hidden = nextHidden;
    for (const listener of Array.from(listeners)) {
      listener();
    }
  };

  return { adapter, listeners, setHidden };
}

function createDeferred<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flushMicrotasks(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
}

test('createVisibilityPoller schedules when visible, enforces single-flight, and continues on true/void', async () => {
  const timer = createMockTimer();
  const doc = createMockDocument(false);
  const deferreds: Array<ReturnType<typeof createDeferred<boolean | void>>> = [];
  let pollCalls = 0;

  const poller = createVisibilityPoller({
    intervalMs: 2500,
    timer: timer.adapter,
    doc: doc.adapter,
    poll: async () => {
      pollCalls += 1;
      const d = createDeferred<boolean | void>();
      deferreds.push(d);
      return d.promise;
    },
  });

  poller.start();
  assert.equal(doc.listeners.size, 1);
  assert.equal(timer.pending.size, 1);
  assert.equal(Array.from(timer.pending.values())[0]?.delayMs, 2500);

  // First tick starts poll 1
  assert.equal(timer.fireNext(), true);
  assert.equal(pollCalls, 1);
  assert.equal(timer.pending.size, 0);

  // Overlapping visibility event while active must not start a second concurrent poll
  doc.setHidden(false);
  assert.equal(pollCalls, 1);

  // Resolving poll 1 with void triggers immediate follow-up because refreshOnVisible was set
  deferreds[0].resolve(undefined);
  await flushMicrotasks();
  assert.equal(pollCalls, 2);
  assert.equal(timer.pending.size, 0);

  // Resolving poll 2 with true schedules next timer
  deferreds[1].resolve(true);
  await flushMicrotasks();
  assert.equal(timer.pending.size, 1);

  // Resolving poll 3 with false stops rescheduling
  assert.equal(timer.fireNext(), true);
  assert.equal(pollCalls, 3);
  deferreds[2].resolve(false);
  await flushMicrotasks();
  assert.equal(timer.pending.size, 0);

  poller.stop();
  assert.equal(doc.listeners.size, 0);
});

test('createVisibilityPoller pauses and aborts on hide, and resumes immediately on show', async () => {
  const timer = createMockTimer();
  const doc = createMockDocument(true);
  const signals: AbortSignal[] = [];
  const deferreds: Array<ReturnType<typeof createDeferred<boolean | void>>> = [];

  const poller = createVisibilityPoller({
    intervalMs: 3000,
    timer: timer.adapter,
    doc: doc.adapter,
    poll: async (signal) => {
      signals.push(signal);
      const d = createDeferred<boolean | void>();
      deferreds.push(d);
      return d.promise;
    },
  });

  // Starting while hidden must not schedule a timer
  poller.start();
  assert.equal(timer.pending.size, 0);
  assert.equal(signals.length, 0);

  // Showing while idle triggers an immediate poll
  doc.setHidden(false);
  assert.equal(signals.length, 1);
  assert.equal(signals[0].aborted, false);

  // Hiding while active aborts the in-flight controller
  doc.setHidden(true);
  assert.equal(signals[0].aborted, true);

  // Showing again before the aborted poll settles sets refreshOnVisible
  doc.setHidden(false);
  assert.equal(signals.length, 1);

  // Even if the aborted poll returns false, its return value is ignored and refreshOnVisible fires
  deferreds[0].resolve(false);
  await flushMicrotasks();
  assert.equal(signals.length, 2);
  assert.equal(signals[1].aborted, false);

  // Complete second poll normally -> schedules timer, then hide clears it
  deferreds[1].resolve(true);
  await flushMicrotasks();
  assert.equal(timer.pending.size, 1);

  doc.setHidden(true);
  assert.equal(timer.pending.size, 0);

  poller.stop();
});

test('createVisibilityPoller honors shouldSkip without creating AbortController and tracks onControllerChange', async () => {
  const timer = createMockTimer();
  const doc = createMockDocument(false);
  let skip = true;
  let pollCalls = 0;
  const controllerEvents: Array<AbortController | null> = [];
  const deferred = createDeferred<boolean>();

  const poller = createVisibilityPoller({
    intervalMs: 2800,
    timer: timer.adapter,
    doc: doc.adapter,
    shouldSkip: () => skip,
    onControllerChange: (controller) => {
      controllerEvents.push(controller);
    },
    poll: async () => {
      pollCalls += 1;
      return deferred.promise;
    },
  });

  poller.start();
  assert.equal(timer.pending.size, 1);

  // Tick while shouldSkip() === true: reschedules without invoking poll or onControllerChange
  assert.equal(timer.fireNext(), true);
  assert.equal(pollCalls, 0);
  assert.equal(controllerEvents.length, 0);
  assert.equal(timer.pending.size, 1);

  // Allow poll on next tick
  skip = false;
  assert.equal(timer.fireNext(), true);
  assert.equal(pollCalls, 1);
  assert.equal(controllerEvents.length, 1);
  assert.ok(controllerEvents[0] instanceof AbortController);

  // Completing poll notifies onControllerChange(null) and reschedules
  deferred.resolve(true);
  await flushMicrotasks();
  assert.equal(controllerEvents.length, 2);
  assert.equal(controllerEvents[1], null);
  assert.equal(timer.pending.size, 1);

  poller.stop();
});

test('createVisibilityPoller stop aborts in-flight poll, clears timer, removes listener, and is idempotent', async () => {
  const timer = createMockTimer();
  const doc = createMockDocument(false);
  const controllerEvents: Array<AbortController | null> = [];
  const deferred = createDeferred<boolean>();
  let capturedSignal: AbortSignal | null = null;

  const poller = createVisibilityPoller({
    intervalMs: 2500,
    timer: timer.adapter,
    doc: doc.adapter,
    onControllerChange: (controller) => {
      controllerEvents.push(controller);
    },
    poll: async (signal) => {
      capturedSignal = signal;
      return deferred.promise;
    },
  });

  poller.start();
  assert.equal(timer.fireNext(), true);
  assert.ok(capturedSignal);
  assert.equal((capturedSignal as AbortSignal).aborted, false);
  assert.equal(controllerEvents.length, 1);

  poller.stop();
  assert.equal((capturedSignal as AbortSignal).aborted, true);
  assert.equal(doc.listeners.size, 0);
  assert.equal(timer.pending.size, 0);
  assert.deepEqual(controllerEvents.slice(-1), [null]);

  // Calling stop again is a no-op
  poller.stop();
  assert.equal(controllerEvents.length, 2);

  // Settling the aborted poll after stop must not reschedule or re-notify
  deferred.resolve(true);
  await flushMicrotasks();
  assert.equal(timer.pending.size, 0);
  assert.equal(controllerEvents.length, 2);
});
