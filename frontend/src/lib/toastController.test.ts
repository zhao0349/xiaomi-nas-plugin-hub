import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { NotificationCenterProvider } from '../components/NotificationCenterProvider.tsx';
import { ToastBanner } from '../components/ToastBanner.tsx';
import { NVR_NOTIFICATION_STAGES } from './nvrState.ts';
import {
  TOAST_AUTO_DISMISS_MS,
  ToastAutoDismissController,
  bindGlobalToastHandler,
  getToastAnnouncementPoliteness,
  resolveToastDurationMs,
  type GlobalToastHost,
  type ToastOptions,
  type ToastTone,
} from './toastController.ts';

test('bindGlobalToastHandler stacks live callbacks safely and NVR stages stay Chinese', () => {
  const host: GlobalToastHost = {};
  const callsA: string[] = [];
  const callsB: string[] = [];

  const unbindA = bindGlobalToastHandler(host, (msg) => callsA.push(msg));
  host.__hgShowToast?.('first');
  assert.deepEqual(callsA, ['first']);

  // Nested mount overrides active handler, then restores outer callback on unmount.
  const unbindB = bindGlobalToastHandler(host, (msg) => callsB.push(msg));
  host.__hgShowToast?.('second');
  assert.deepEqual(callsB, ['second']);

  unbindB();
  unbindB(); // idempotent repeat unbind must not remove outer handler
  host.__hgShowToast?.('restored');
  assert.deepEqual(callsA, ['first', 'restored']);

  // Out-of-order unmount must not clobber newer callback or resurrect unmounted callback.
  const callsC: string[] = [];
  const unbindC = bindGlobalToastHandler(host, (msg) => callsC.push(msg));
  unbindA();
  host.__hgShowToast?.('still-c');
  assert.deepEqual(callsC, ['still-c']);
  unbindC();
  assert.equal(host.__hgShowToast, undefined);

  const rawEnglish = new Set(['preparing', 'exporting', 'dispatched', 'scanning', 'completed', 'failed', 'running', 'queued']);
  const stageValues = Object.values(NVR_NOTIFICATION_STAGES);
  assert.ok(stageValues.length >= 6);
  for (const label of stageValues) {
    assert.ok(label.trim().length > 0);
    assert.equal(rawEnglish.has(label.toLowerCase()), false, `Unexpected raw English stage: ${label}`);
    assert.match(label, /[\u4e00-\u9fff]/, `Expected Chinese stage label, got: ${label}`);
  }
});

test('bindGlobalToastHandler forwards optional ToastOptions while preserving single-arg calls', () => {
  const host: GlobalToastHost = {};
  const received: Array<{ msg: string; options?: ToastOptions }> = [];
  const unbind = bindGlobalToastHandler(host, (msg, options) => {
    received.push({ msg, options });
  });

  host.__hgShowToast?.('neutral notice');
  host.__hgShowToast?.('unsigned warning', { tone: 'error' });
  host.__hgShowToast?.('third-party warning', { tone: 'warn' });
  unbind();

  assert.deepEqual(received, [
    { msg: 'neutral notice', options: undefined },
    { msg: 'unsigned warning', options: { tone: 'error' } },
    { msg: 'third-party warning', options: { tone: 'warn' } },
  ]);
});

test('ToastBanner maps tones to semantic classes and icons without duplicating live-region roles', () => {
  // Default tone (info) uses info-circle and omits live-region attributes (owned by NotificationCenterProvider)
  const defaultHtml = renderToStaticMarkup(
    React.createElement(ToastBanner, {
      message: '已发起更新检查',
      toastKey: 1,
      onDismiss: () => {},
    }),
  );
  assert.ok(defaultHtml.includes('hg-toast-tone-info'));
  assert.ok(defaultHtml.includes('data-tone="info"'));
  assert.ok(!defaultHtml.includes('role="status"'));
  assert.ok(!defaultHtml.includes('role="alert"'));
  assert.ok(!defaultHtml.includes('aria-live='));
  assert.ok(defaultHtml.includes('x1="12" y1="11" x2="12" y2="16"')); // info-circle
  assert.ok(!defaultHtml.includes('M12 3L4.5 6.2')); // must not render shield-check

  // Success uses check-circle and omits live-region attributes
  const successHtml = renderToStaticMarkup(
    React.createElement(ToastBanner, {
      message: '新密码已保存',
      toastKey: 2,
      tone: 'success',
      onDismiss: () => {},
    }),
  );
  assert.ok(successHtml.includes('hg-toast-tone-success'));
  assert.ok(successHtml.includes('data-tone="success"'));
  assert.ok(!successHtml.includes('role="status"'));
  assert.ok(!successHtml.includes('role="alert"'));
  assert.ok(!successHtml.includes('aria-live='));
  assert.ok(successHtml.includes('8.5 12.2 11 14.8 15.8 9.5')); // check-circle

  // Warn uses alert-triangle and omits live-region attributes
  const warnHtml = renderToStaticMarkup(
    React.createElement(ToastBanner, {
      message: '三方签名·来自其他作者',
      toastKey: 3,
      tone: 'warn',
      onDismiss: () => {},
    }),
  );
  assert.ok(warnHtml.includes('hg-toast-tone-warn'));
  assert.ok(warnHtml.includes('data-tone="warn"'));
  assert.ok(!warnHtml.includes('role="alert"'));
  assert.ok(!warnHtml.includes('role="status"'));
  assert.ok(!warnHtml.includes('aria-live='));
  assert.ok(warnHtml.includes('M10.3 4.2L2.8 17.2')); // alert-triangle

  // Error uses alert-triangle and omits live-region attributes
  const errorHtml = renderToStaticMarkup(
    React.createElement(ToastBanner, {
      message: '无签名·无法验证其来源与完整性',
      toastKey: 4,
      tone: 'error',
      onDismiss: () => {},
    }),
  );
  assert.ok(errorHtml.includes('hg-toast-tone-error'));
  assert.ok(errorHtml.includes('data-tone="error"'));
  assert.ok(!errorHtml.includes('role="alert"'));
  assert.ok(!errorHtml.includes('role="status"'));
  assert.ok(!errorHtml.includes('aria-live='));
  assert.ok(errorHtml.includes('M10.3 4.2L2.8 17.2')); // alert-triangle

  // Idle (message: null) also omits live-region attributes
  const idleHtml = renderToStaticMarkup(
    React.createElement(ToastBanner, {
      message: null,
      toastKey: 4,
      tone: 'warn',
      onDismiss: () => {},
    }),
  );
  assert.ok(!idleHtml.includes('role="alert"'));
  assert.ok(!idleHtml.includes('role="status"'));
  assert.ok(!idleHtml.includes('aria-live='));
});

test('NotificationCenterProvider mounts dual persistent polite and assertive hidden live regions', () => {
  const html = renderToStaticMarkup(
    React.createElement(NotificationCenterProvider, {
      ownerPluginId: 'hub',
      ownerLabel: '插件中心',
      pollSuspended: true,
      children: React.createElement('div', null, 'child'),
    }),
  );
  assert.match(
    html,
    /<div[^>]*class="hg-sr-only"[^>]*role="status"[^>]*aria-live="polite"[^>]*aria-atomic="true"[^>]*data-testid="hg-live-announcer"/,
  );
  assert.match(
    html,
    /<div[^>]*class="hg-sr-only"[^>]*role="alert"[^>]*aria-live="assertive"[^>]*aria-atomic="true"[^>]*data-testid="hg-live-announcer-assertive"/,
  );
  // Exactly one polite and one assertive live region exist
  assert.equal((html.match(/aria-live="polite"/g) ?? []).length, 1);
  assert.equal((html.match(/aria-live="assertive"/g) ?? []).length, 1);
});

test('all four toast tones route politeness properly and auto-dismiss by default', () => {
  const tones: ToastTone[] = ['info', 'success', 'warn', 'error'];
  assert.equal(getToastAnnouncementPoliteness('info'), 'polite');
  assert.equal(getToastAnnouncementPoliteness('success'), 'polite');
  assert.equal(getToastAnnouncementPoliteness('warn'), 'assertive');
  assert.equal(getToastAnnouncementPoliteness('error'), 'assertive');

  // Custom durationMs falls back to TOAST_AUTO_DISMISS_MS for invalid values
  assert.equal(resolveToastDurationMs(), TOAST_AUTO_DISMISS_MS);
  assert.equal(resolveToastDurationMs({ durationMs: 8000 }), 8000);
  assert.equal(resolveToastDurationMs({ durationMs: 0 }), TOAST_AUTO_DISMISS_MS);
  assert.equal(resolveToastDurationMs({ durationMs: -100 }), TOAST_AUTO_DISMISS_MS);
  assert.equal(resolveToastDurationMs({ durationMs: Number.NaN }), TOAST_AUTO_DISMISS_MS);

  // Every tone (info/success/warn/error) auto-dismisses cleanly when started with default duration
  for (const tone of tones) {
    let nowMs = 0;
    let nextTimerId = 1;
    let expired = 0;
    const timers = new Map<number, { fn: () => void; fireAt: number }>();
    const ctrl = new ToastAutoDismissController({
      now: () => nowMs,
      onExpire: () => {
        expired += 1;
      },
      scheduleTimer: (fn, delayMs) => {
        const id = nextTimerId++;
        timers.set(id, { fn, fireAt: nowMs + delayMs });
        return id;
      },
      clearTimer: (id) => {
        timers.delete(id);
      },
    });
    const duration = resolveToastDurationMs({ tone });
    ctrl.start(duration);
    assert.equal(timers.size, 1, `Expected auto-dismiss timer for tone=${tone}`);
    nowMs += duration;
    for (const [id, entry] of Array.from(timers.entries())) {
      if (entry.fireAt <= nowMs) {
        timers.delete(id);
        entry.fn();
      }
    }
    assert.equal(expired, 1, `Expected tone=${tone} to auto-dismiss after ${duration}ms`);
  }
});

test('ToastAutoDismissController pauses on hover, focus, and visibility change, resumes remaining time, and supports manual stop', () => {
  let nowMs = 1000;
  let nextTimerId = 1;
  const timers = new Map<number, { fn: () => void; fireAt: number }>();
  let expiredCount = 0;

  const ctrl = new ToastAutoDismissController({
    now: () => nowMs,
    onExpire: () => {
      expiredCount += 1;
    },
    scheduleTimer: (fn, delayMs) => {
      const id = nextTimerId++;
      timers.set(id, { fn, fireAt: nowMs + delayMs });
      return id;
    },
    clearTimer: (id) => {
      timers.delete(id);
    },
  });

  const advance = (ms: number) => {
    nowMs += ms;
    for (const [id, entry] of Array.from(timers.entries())) {
      if (entry.fireAt <= nowMs) {
        timers.delete(id);
        entry.fn();
      }
    }
  };

  // Start a 5000ms toast
  ctrl.start(5000);
  assert.equal(timers.size, 1);

  // Advance 2000ms, then hover -> pauses with 3000ms remaining
  advance(2000);
  ctrl.setPausedReason('hover', true);
  assert.equal(timers.size, 0);
  assert.equal(ctrl.getRemainingMs(), 3000);

  // Wait 10 seconds while hovered -> does not expire
  advance(10_000);
  assert.equal(expiredCount, 0);

  // Focus inside toast while still hovered, then mouse leaves -> still paused by focus
  ctrl.setPausedReason('focus', true);
  ctrl.setPausedReason('hover', false);
  assert.equal(timers.size, 0);
  advance(5000);
  assert.equal(expiredCount, 0);

  // Blur -> resumes with 3000ms remaining
  ctrl.setPausedReason('focus', false);
  assert.equal(timers.size, 1);
  advance(2999);
  assert.equal(expiredCount, 0);
  advance(1);
  assert.equal(expiredCount, 1);

  // Page visibility hidden pauses countdown and resumes when visible
  ctrl.start(4000);
  advance(1500);
  ctrl.setPausedReason('hidden', true);
  assert.equal(timers.size, 0);
  assert.equal(ctrl.getRemainingMs(), 2500);
  advance(8000);
  assert.equal(expiredCount, 1);
  ctrl.setPausedReason('hidden', false);
  advance(2500);
  assert.equal(expiredCount, 2);

  // Manual stop (dismiss button / Escape / click) cancels pending timer immediately
  ctrl.start(5000);
  assert.equal(timers.size, 1);
  ctrl.stop();
  assert.equal(timers.size, 0);
  assert.equal(ctrl.getRemainingMs(), 0);
  advance(10_000);
  assert.equal(expiredCount, 2);
});
