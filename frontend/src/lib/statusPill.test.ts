import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { OfficialAppsMonitor } from '../components/OfficialAppsMonitor.tsx';
import { StatusPill, type AccessibleTooltipProps, type StatusPillProps } from '../components/StatusPill.tsx';
import {
  formatChartSliderValueText,
  INITIAL_STATUS_PILL_TOOLTIP_STATE,
  isStatusPillTooltipOpen,
  reduceStatusPillTooltipState,
} from './statusPillState.ts';

const SRC_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

interface FakeTimerEntry {
  callback: () => void;
  dueAt: number;
}

function mountStatusPillHarness(props: StatusPillProps) {
  let now = 0;
  let nextTimerId = 1;
  const timers = new Map<number, FakeTimerEntry>();
  const prevWindow = (globalThis as Record<string, unknown>).window;
  (globalThis as Record<string, unknown>).window = {
    setTimeout(callback: () => void, delay = 0) {
      const id = nextTimerId++;
      timers.set(id, { callback, dueAt: now + delay });
      return id;
    },
    clearTimeout(id: number) {
      timers.delete(id);
    },
  };

  const slots: unknown[] = [];
  let cursor = 0;
  const internals = (
    React as unknown as {
      __CLIENT_INTERNALS_DO_NOT_USE_OR_WARN_USERS_THEY_CANNOT_UPGRADE: { H: unknown };
    }
  ).__CLIENT_INTERNALS_DO_NOT_USE_OR_WARN_USERS_THEY_CANNOT_UPGRADE;
  const prevDispatcher = internals.H;

  let currentTree: React.ReactElement | null = null;
  const render = (): React.ReactElement => {
    cursor = 0;
    internals.H = {
      useId: () => 'test-id',
      useRef: <T,>(initial: T) => {
        const idx = cursor++;
        if (!(idx in slots)) {
          slots[idx] = { current: initial };
        }
        return slots[idx] as { current: T };
      },
      useState: <T,>(initial: T | (() => T)) => {
        const idx = cursor++;
        if (!(idx in slots)) {
          slots[idx] = typeof initial === 'function' ? (initial as () => T)() : initial;
        }
        const setState = (next: T | ((prev: T) => T)) => {
          slots[idx] = typeof next === 'function' ? (next as (prev: T) => T)(slots[idx] as T) : next;
          render();
        };
        return [slots[idx] as T, setState] as const;
      },
      useReducer: <S, A>(reducer: (state: S, action: A) => S, initial: S) => {
        const idx = cursor++;
        if (!(idx in slots)) {
          slots[idx] = initial;
        }
        const dispatch = (action: A) => {
          slots[idx] = reducer(slots[idx] as S, action);
          render();
        };
        return [slots[idx] as S, dispatch] as const;
      },
      useCallback: <T,>(fn: T) => {
        cursor++;
        return fn;
      },
      useEffect: () => {
        cursor++;
      },
    };
    try {
      currentTree = StatusPill(props) as React.ReactElement;
      return currentTree;
    } finally {
      internals.H = prevDispatcher;
    }
  };

  render();

  const getElements = () => {
    const children = React.Children.toArray(
      (currentTree?.props as { children?: React.ReactNode }).children,
    ) as React.ReactElement[];
    return {
      buttonProps: children[0].props as React.ButtonHTMLAttributes<HTMLButtonElement>,
      tooltipProps: children[1].props as AccessibleTooltipProps,
    };
  };

  const advanceTime = (ms: number) => {
    now += ms;
    while (true) {
      let dueId: number | null = null;
      let dueAt = Infinity;
      for (const [id, entry] of timers.entries()) {
        if (entry.dueAt <= now && entry.dueAt < dueAt) {
          dueId = id;
          dueAt = entry.dueAt;
        }
      }
      if (dueId === null) {
        break;
      }
      const entry = timers.get(dueId);
      timers.delete(dueId);
      entry?.callback();
    }
  };

  const cleanup = () => {
    timers.clear();
    if (prevWindow === undefined) {
      delete (globalThis as Record<string, unknown>).window;
    } else {
      (globalThis as Record<string, unknown>).window = prevWindow;
    }
  };

  return {
    getElements,
    advanceTime,
    pendingTimerCount: () => timers.size,
    cleanup,
  };
}

test('reduceStatusPillTooltipState supports hover, focus, click toggle, and Escape dismissal without moving focus', () => {
  let state = INITIAL_STATUS_PILL_TOOLTIP_STATE;
  assert.equal(isStatusPillTooltipOpen(state), false);

  // Hover opens and leave closes
  state = reduceStatusPillTooltipState(state, { type: 'pointerEnter' });
  assert.equal(isStatusPillTooltipOpen(state), true);
  state = reduceStatusPillTooltipState(state, { type: 'pointerLeave' });
  assert.equal(isStatusPillTooltipOpen(state), false);

  // Focus opens, Escape dismisses while keeping focused=true so focus does not move
  state = reduceStatusPillTooltipState(state, { type: 'focus' });
  assert.equal(isStatusPillTooltipOpen(state), true);
  state = reduceStatusPillTooltipState(state, { type: 'escapeDismiss' });
  assert.equal(state.focused, true);
  assert.equal(isStatusPillTooltipOpen(state), false);

  // Blur resets dismissedByEscape so next focus reopens cleanly
  state = reduceStatusPillTooltipState(state, { type: 'blur' });
  assert.equal(state.dismissedByEscape, false);
  state = reduceStatusPillTooltipState(state, { type: 'focus' });
  assert.equal(isStatusPillTooltipOpen(state), true);

  // Click/tap toggles open and closed, and outsideDismiss closes
  state = INITIAL_STATUS_PILL_TOOLTIP_STATE;
  state = reduceStatusPillTooltipState(state, { type: 'toggleClick' });
  assert.equal(isStatusPillTooltipOpen(state), true);
  state = reduceStatusPillTooltipState(state, { type: 'toggleClick' });
  assert.equal(isStatusPillTooltipOpen(state), false);
  state = reduceStatusPillTooltipState(state, { type: 'toggleClick' });
  assert.equal(isStatusPillTooltipOpen(state), true);
  state = reduceStatusPillTooltipState(state, { type: 'outsideDismiss' });
  assert.equal(isStatusPillTooltipOpen(state), false);
});

test('StatusPill renders static badge, interactive tooltip, and interactive disclosure with proper ARIA attributes', () => {
  const staticHtml = renderToStaticMarkup(
    React.createElement(StatusPill, {
      mode: 'static',
      className: 'hg-chart-popover-lock-badge',
      testId: 'lock-badge',
      children: [
        React.createElement('span', { key: 'dot', className: 'hg-chart-popover-lock-dot', 'aria-hidden': 'true' }),
        React.createElement('span', { key: 'label' }, '已锁定'),
      ],
    }),
  );
  assert.match(staticHtml, /^<span[^>]*data-testid="lock-badge"/);
  assert.match(staticHtml, /已锁定/);
  assert.doesNotMatch(staticHtml, /\stitle=/);

  const tooltipClosedHtml = renderToStaticMarkup(
    React.createElement(StatusPill, {
      mode: 'tooltip',
      className: 'hg-dm-status-pill hg-pill-system',
      testId: 'docker-miot-protected-badge',
      popoverTestId: 'docker-miot-protected-tooltip',
      content: '小米 NAS 系统核心容器，禁止停止或删除',
      children: '系统核心',
    }),
  );
  assert.match(tooltipClosedHtml, /<button[^>]*type="button"[^>]*data-testid="docker-miot-protected-badge"/);
  assert.doesNotMatch(tooltipClosedHtml, /aria-describedby=/);
  assert.doesNotMatch(tooltipClosedHtml, /role="tooltip"/);
  assert.doesNotMatch(tooltipClosedHtml, /\stitle=/);

  const tooltipOpenHtml = renderToStaticMarkup(
    React.createElement(StatusPill, {
      mode: 'tooltip',
      defaultOpen: true,
      className: 'hg-dm-status-pill hg-pill-system',
      testId: 'docker-miot-protected-badge',
      popoverTestId: 'docker-miot-protected-tooltip',
      content: '小米 NAS 系统核心容器，禁止停止或删除',
      children: '系统核心',
    }),
  );
  const describedByMatch = tooltipOpenHtml.match(/aria-describedby="([^"]+)"/);
  assert.ok(describedByMatch, 'open tooltip trigger must expose aria-describedby');
  assert.match(
    tooltipOpenHtml,
    new RegExp(`id="${describedByMatch[1]}"[^>]*role="tooltip"[^>]*data-testid="docker-miot-protected-tooltip"`),
  );
  assert.match(tooltipOpenHtml, /小米 NAS 系统核心容器，禁止停止或删除/);

  const disclosureOpenHtml = renderToStaticMarkup(
    React.createElement(StatusPill, {
      mode: 'disclosure',
      defaultOpen: true,
      className: 'hg-official-abnormal-pill',
      testId: 'abnormal-pill',
      popoverTestId: 'abnormal-popover',
      popoverLabel: '百度网盘 异常状态与排查建议',
      content: React.createElement('p', null, '请在小米官方应用市场或原安装渠道排查或启动'),
      children: '异常：百度网盘',
    }),
  );
  const controlsMatch = disclosureOpenHtml.match(/aria-controls="([^"]+)"/);
  assert.ok(controlsMatch, 'disclosure trigger must expose aria-controls');
  assert.match(disclosureOpenHtml, /aria-expanded="true"/);
  assert.match(
    disclosureOpenHtml,
    new RegExp(`id="${controlsMatch[1]}"[^>]*role="region"[^>]*aria-label="百度网盘 异常状态与排查建议"`),
  );
});

test('OfficialAppsMonitor renders abnormal app pills as keyboard-focusable disclosure buttons without title attributes', () => {
  const html = renderToStaticMarkup(
    React.createElement(OfficialAppsMonitor, {
      apps: [
        {
          id: 'baidunetdisk',
          name: '百度网盘',
          status: 'stopped',
          version: '2.3.1',
          installed: true,
          healthy: false,
        },
        {
          id: 'thunder',
          name: '迅雷',
          status: 'running',
          version: '1.0.0',
          installed: true,
          healthy: true,
        },
      ],
    }),
  );

  assert.match(
    html,
    /<button[^>]*type="button"[^>]*aria-expanded="false"[^>]*aria-controls="[^"]+"[^>]*data-testid="official-app-abnormal-baidunetdisk"/,
  );
  assert.match(html, /异常：百度网盘/);
  assert.doesNotMatch(html, /\stitle=/);
});

test('formatChartSliderValueText appends locked indicator only when pinned', () => {
  const unlocked = formatChartSliderValueText({
    position: 4,
    total: 24,
    timeLabel: '14:00',
    metricLabel: 'CPU 负载',
    formattedValue: '28%',
    pinned: false,
  });
  assert.equal(unlocked, '第 4 / 24 点，14:00，CPU 负载 28%');

  const locked = formatChartSliderValueText({
    position: 4,
    total: 24,
    timeLabel: '14:00',
    metricLabel: 'CPU 负载',
    formattedValue: '28%',
    pinned: true,
  });
  assert.equal(locked, '第 4 / 24 点，14:00，CPU 负载 28%，已锁定');
});

test('InteractiveChart, OfficialAppsMonitor, and DockerWorkbench use StatusPill with zero title-only status indicators', () => {
  const chartSrc = fs.readFileSync(path.join(SRC_DIR, 'components/InteractiveChart.tsx'), 'utf8');
  assert.ok(chartSrc.includes('data-testid="chart-locked-ring"'), 'InteractiveChart must render non-color locked ring');
  assert.ok(chartSrc.includes('testId="chart-popover-lock-badge"'), 'InteractiveChart must render StatusPill lock badge');
  assert.ok(chartSrc.includes('<span>已锁定</span>'), 'InteractiveChart must render visible 已锁定 text');
  assert.equal(chartSrc.includes('title="已锁定采样点"'), false, 'InteractiveChart must not use title-only lock dot');

  const officialSrc = fs.readFileSync(path.join(SRC_DIR, 'components/OfficialAppsMonitor.tsx'), 'utf8');
  assert.equal(officialSrc.includes('title='), false, 'OfficialAppsMonitor must not use title attributes');
  assert.ok(officialSrc.includes('<StatusPill'), 'OfficialAppsMonitor must use shared StatusPill');

  const dockerSrc =
    fs.readFileSync(path.join(SRC_DIR, 'workbenches/DockerWorkbench.tsx'), 'utf8') +
    '\n' +
    fs.readFileSync(path.join(SRC_DIR, 'workbenches/docker/ContainersTab.tsx'), 'utf8');
  assert.equal(
    dockerSrc.includes('title="小米 NAS 系统核心容器，禁止停止或删除"'),
    false,
    'DockerWorkbench must not hide core protection rule in a title attribute',
  );
  assert.equal(
    dockerSrc.includes('title="由 Plugin Hub 托管的容器"'),
    false,
    'DockerWorkbench must not hide hub-managed description in a title attribute',
  );
  assert.equal(
    dockerSrc.includes('title={`属于 Compose 编排栈 ${container.composeProject}`}'),
    false,
    'DockerWorkbench must not hide Compose stack description in a title attribute',
  );
  assert.ok(
    dockerSrc.includes('testId="docker-miot-protected-badge"'),
    'DockerWorkbench must migrate protected badge to StatusPill',
  );
});

test('StatusPill preserves pending pointerLeave timer when Tab blurs within 150ms of hover leave', () => {
  const harness = mountStatusPillHarness({
    mode: 'tooltip',
    testId: 'docker-miot-protected-badge',
    popoverTestId: 'docker-miot-protected-tooltip',
    content: '小米 NAS 系统核心容器，禁止停止或删除',
    children: '系统核心',
  });
  try {
    // 1. Hover + keyboard focus simultaneously
    harness.getElements().buttonProps.onPointerEnter?.({ pointerType: 'mouse' } as React.PointerEvent<HTMLButtonElement>);
    harness.getElements().buttonProps.onFocus?.({} as React.FocusEvent<HTMLButtonElement>);
    assert.equal(harness.getElements().tooltipProps.open, true);

    // 2. Pointer leaves -> schedules 150ms leave timer
    harness.getElements().buttonProps.onPointerLeave?.({ pointerType: 'mouse' } as React.PointerEvent<HTMLButtonElement>);
    assert.equal(harness.pendingTimerCount(), 1);
    assert.equal(harness.getElements().tooltipProps.open, true);

    // 3. Within 150ms, Tab blurs the trigger -> leave timer must remain active
    harness.advanceTime(50);
    harness.getElements().buttonProps.onBlur?.({ relatedTarget: null } as React.FocusEvent<HTMLButtonElement>);
    assert.equal(harness.pendingTimerCount(), 1);

    // 4. After remaining 100ms, leave timer fires and closes tooltip instead of sticking open
    harness.advanceTime(100);
    assert.equal(harness.pendingTimerCount(), 0);
    assert.equal(harness.getElements().tooltipProps.open, false);
    assert.equal(harness.getElements().buttonProps['aria-describedby'], undefined);

    // 5. Hover -> pointerLeave -> keyboard focus within 150ms -> timer clears hovered while focused -> blur closes cleanly
    harness.getElements().buttonProps.onPointerEnter?.({ pointerType: 'mouse' } as React.PointerEvent<HTMLButtonElement>);
    harness.getElements().buttonProps.onPointerLeave?.({ pointerType: 'mouse' } as React.PointerEvent<HTMLButtonElement>);
    harness.advanceTime(50);
    harness.getElements().buttonProps.onFocus?.({} as React.FocusEvent<HTMLButtonElement>);
    harness.advanceTime(100);
    assert.equal(harness.getElements().tooltipProps.open, true);
    harness.getElements().buttonProps.onBlur?.({ relatedTarget: null } as React.FocusEvent<HTMLButtonElement>);
    assert.equal(harness.getElements().tooltipProps.open, false);

    // 6. Moving pointer into popover after blur within 150ms keeps tooltip open until popover leave completes
    harness.getElements().buttonProps.onPointerEnter?.({ pointerType: 'mouse' } as React.PointerEvent<HTMLButtonElement>);
    harness.getElements().buttonProps.onFocus?.({} as React.FocusEvent<HTMLButtonElement>);
    harness.getElements().buttonProps.onPointerLeave?.({ pointerType: 'mouse' } as React.PointerEvent<HTMLButtonElement>);
    harness.advanceTime(50);
    harness.getElements().buttonProps.onBlur?.({ relatedTarget: null } as React.FocusEvent<HTMLButtonElement>);
    harness.advanceTime(50);
    harness.getElements().tooltipProps.onPointerEnter?.({ pointerType: 'mouse' } as React.PointerEvent<HTMLDivElement>);
    assert.equal(harness.pendingTimerCount(), 0);
    assert.equal(harness.getElements().tooltipProps.open, true);
    harness.getElements().tooltipProps.onPointerLeave?.({ pointerType: 'mouse' } as React.PointerEvent<HTMLDivElement>);
    harness.advanceTime(150);
    assert.equal(harness.getElements().tooltipProps.open, false);
  } finally {
    harness.cleanup();
  }
});

test('StatusPill resets pointerDownRef on pointercancel so subsequent keyboard focus opens tooltip', () => {
  const harness = mountStatusPillHarness({
    mode: 'tooltip',
    testId: 'docker-miot-protected-badge',
    popoverTestId: 'docker-miot-protected-tooltip',
    content: '小米 NAS 系统核心容器，禁止停止或删除',
    children: '系统核心',
  });
  try {
    // 1. Touch pointerdown followed by scroll-induced pointercancel (no click, no blur)
    harness.getElements().buttonProps.onPointerDown?.({ pointerType: 'touch' } as React.PointerEvent<HTMLButtonElement>);
    harness.getElements().buttonProps.onPointerCancel?.({ pointerType: 'touch' } as React.PointerEvent<HTMLButtonElement>);
    assert.equal(harness.getElements().tooltipProps.open, false);

    // 2. Subsequent keyboard focus must open the tooltip normally
    harness.getElements().buttonProps.onFocus?.({} as React.FocusEvent<HTMLButtonElement>);
    assert.equal(harness.getElements().tooltipProps.open, true);
    assert.ok(harness.getElements().buttonProps['aria-describedby']);

    // 3. Blur closes, and normal two-tap touch toggle still works without premature focus toggle
    harness.getElements().buttonProps.onBlur?.({ relatedTarget: null } as React.FocusEvent<HTMLButtonElement>);
    assert.equal(harness.getElements().tooltipProps.open, false);

    harness.getElements().buttonProps.onPointerDown?.({ pointerType: 'touch' } as React.PointerEvent<HTMLButtonElement>);
    harness.getElements().buttonProps.onFocus?.({} as React.FocusEvent<HTMLButtonElement>);
    assert.equal(harness.getElements().tooltipProps.open, false);
    harness.getElements().buttonProps.onClick?.({} as React.MouseEvent<HTMLButtonElement>);
    assert.equal(harness.getElements().tooltipProps.open, true);

    harness.getElements().buttonProps.onPointerDown?.({ pointerType: 'touch' } as React.PointerEvent<HTMLButtonElement>);
    harness.getElements().buttonProps.onClick?.({} as React.MouseEvent<HTMLButtonElement>);
    assert.equal(harness.getElements().tooltipProps.open, false);
  } finally {
    harness.cleanup();
  }
});
