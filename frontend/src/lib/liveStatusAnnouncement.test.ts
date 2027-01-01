import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { LiveStatusRegion } from '../components/LiveStatusRegion.tsx';
import { OfficialAppsMonitor } from '../components/OfficialAppsMonitor.tsx';
import { WebAppSection } from '../components/WebAppSection.tsx';
import {
  createStatusAnnouncementController,
  DEFAULT_REANNOUNCE_RESET_MS,
  DEFAULT_STATUS_DEBOUNCE_MS,
  formatMarketLiveStatusMessage,
  formatOfficialAppsMonitorAnnouncement,
  type StatusAnnouncementTimerAdapter,
} from './liveStatusAnnouncement.ts';
import { resolveMarketEmptyDisplayState, type WebAppCardItem } from './webApps.ts';
import type { OfficialAppItem } from './pluginCardState.ts';

interface ScheduledTimer {
  id: number;
  delayMs: number;
  callback: () => void;
}

function createMockTimer(): {
  adapter: StatusAnnouncementTimerAdapter;
  pending: Map<number, ScheduledTimer>;
  clearedIds: number[];
  fireNext: () => ScheduledTimer | null;
} {
  let nextId = 1;
  const pending = new Map<number, ScheduledTimer>();
  const clearedIds: number[] = [];

  const adapter: StatusAnnouncementTimerAdapter = {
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
    const first = pending.values().next().value as ScheduledTimer | undefined;
    if (!first) {
      return null;
    }
    pending.delete(first.id);
    first.callback();
    return first;
  };

  return { adapter, pending, clearedIds, fireNext };
}

test('createStatusAnnouncementController skips initial mount and debounces rapid typing', () => {
  const timer = createMockTimer();
  const emitted: string[] = [];
  const controller = createStatusAnnouncementController({
    timer: timer.adapter,
    onChange: (text) => emitted.push(text),
  });

  // Initial mount must stay silent and schedule no timers.
  controller.update('当前显示 12 款插件');
  assert.deepEqual(emitted, []);
  assert.equal(timer.pending.size, 0);

  // Rapid typing collapses into a single 300ms debounced announcement.
  controller.update('已找到 6 款插件');
  controller.update('已找到 2 款插件');
  controller.update('未找到匹配插件，已匹配 1 个自定义 Web 应用');

  assert.deepEqual(emitted, []);
  assert.equal(timer.pending.size, 1);
  assert.equal(timer.clearedIds.length, 2);

  const fired = timer.fireNext();
  assert.ok(fired);
  assert.equal(fired.delayMs, DEFAULT_STATUS_DEBOUNCE_MS);
  assert.deepEqual(emitted, ['未找到匹配插件，已匹配 1 个自定义 Web 应用']);
  assert.equal(timer.pending.size, 0);

  controller.dispose();
});

test('createStatusAnnouncementController supports immediate 0ms updates and suppresses identical repeats', () => {
  const timer = createMockTimer();
  const emitted: string[] = [];
  const controller = createStatusAnnouncementController({
    timer: timer.adapter,
    onChange: (text) => emitted.push(text),
  });

  controller.update('其他应用监测：3 个应用正常运行', { delayMs: 0 });
  assert.deepEqual(emitted, []);

  // Re-rendering with identical counts (e.g. toggling #officialAppsNormalPopover) emits nothing.
  controller.update('其他应用监测：3 个应用正常运行', { delayMs: 0 });
  controller.update('其他应用监测：3 个应用正常运行', { delayMs: 0 });
  assert.deepEqual(emitted, []);
  assert.equal(timer.pending.size, 0);

  // State transition emits immediately when delayMs is 0.
  controller.update('其他应用监测：1 个应用异常，2 个应用正常运行', { delayMs: 0 });
  assert.deepEqual(emitted, ['其他应用监测：1 个应用异常，2 个应用正常运行']);
  assert.equal(timer.pending.size, 0);

  controller.dispose();
});

test('createStatusAnnouncementController supports forced re-announcement of identical strings via clear-and-reset', () => {
  const timer = createMockTimer();
  const emitted: string[] = [];
  const controller = createStatusAnnouncementController({
    timer: timer.adapter,
    onChange: (text) => emitted.push(text),
  });

  controller.update('当前显示 5 款插件', { delayMs: 0 });
  controller.update('当前显示 4 款插件', { delayMs: 0 });
  assert.deepEqual(emitted, ['当前显示 4 款插件']);

  // Repeated manual refresh with the same string clears first, then restores after 24ms.
  controller.announceNow('当前显示 4 款插件');
  assert.deepEqual(emitted, ['当前显示 4 款插件', '']);
  assert.equal(timer.pending.size, 1);

  const resetTimer = timer.fireNext();
  assert.ok(resetTimer);
  assert.equal(resetTimer.delayMs, DEFAULT_REANNOUNCE_RESET_MS);
  assert.deepEqual(emitted, ['当前显示 4 款插件', '', '当前显示 4 款插件']);

  // Disposing cancels any pending timers and prevents post-unmount updates.
  controller.update('当前显示 3 款插件');
  assert.equal(timer.pending.size, 1);
  controller.dispose();
  assert.equal(timer.pending.size, 0);
  controller.announceNow('当前显示 2 款插件');
  assert.deepEqual(emitted, ['当前显示 4 款插件', '', '当前显示 4 款插件']);
});

test('createStatusAnnouncementController promotes pending debounced message when switching to 0ms while still deduplicating published text', () => {
  const timer = createMockTimer();
  const emitted: string[] = [];
  const controller = createStatusAnnouncementController({
    timer: timer.adapter,
    onChange: (text) => emitted.push(text),
  });

  // Initial mount baseline remains silent.
  controller.update('当前显示 12 款插件', { delayMs: 0 });
  assert.deepEqual(emitted, []);

  // Message enters 300ms debounce queue (pending, not yet published).
  controller.update('监控运维分类共显示 1 款插件', { delayMs: DEFAULT_STATUS_DEBOUNCE_MS });
  assert.deepEqual(emitted, []);
  assert.equal(timer.pending.size, 1);
  const pendingTimerId = Array.from(timer.pending.keys())[0];

  // Switching the same pending message to 0ms must cancel the old debounce timer and emit immediately.
  controller.update('监控运维分类共显示 1 款插件', { delayMs: 0 });
  assert.deepEqual(emitted, ['监控运维分类共显示 1 款插件']);
  assert.equal(timer.pending.size, 0);
  assert.ok(timer.clearedIds.includes(pendingTimerId));

  // Subsequent non-forced updates with the already-published message are still deduplicated.
  controller.update('监控运维分类共显示 1 款插件', { delayMs: 0 });
  controller.update('监控运维分类共显示 1 款插件', { delayMs: DEFAULT_STATUS_DEBOUNCE_MS });
  assert.deepEqual(emitted, ['监控运维分类共显示 1 款插件']);
  assert.equal(timer.pending.size, 0);

  // If a new message is debounced and then reverts to the already-published message, cancel pending timer without re-emitting.
  controller.update('当前显示 12 款插件', { delayMs: DEFAULT_STATUS_DEBOUNCE_MS });
  assert.equal(timer.pending.size, 1);
  controller.update('监控运维分类共显示 1 款插件', { delayMs: 0 });
  assert.equal(timer.pending.size, 0);
  assert.deepEqual(emitted, ['监控运维分类共显示 1 款插件']);

  controller.dispose();
});

test('formatMarketLiveStatusMessage does not claim missing Web Apps while webAppsLoading is true during plugin-matched search', () => {
  // Plugin matched 1 item, old Web App list has no match yet, and Web Apps are still loading.
  const loadingMessage = formatMarketLiveStatusMessage({
    marketVisible: true,
    loading: false,
    errorMessage: null,
    hasActiveSearch: true,
    filteredPluginCount: 1,
    filteredWebAppCount: 0,
    totalWebAppCount: 2,
    webAppsLoading: true,
  });
  assert.equal(loadingMessage, '已找到 1 款插件，正在读取自定义 Web 应用列表…');
  assert.ok(!loadingMessage.includes('暂无匹配的自定义 Web 应用'));

  // Once Web Apps resolve with a match, final message reflects both sources.
  const resolvedMessage = formatMarketLiveStatusMessage({
    marketVisible: true,
    loading: false,
    errorMessage: null,
    hasActiveSearch: true,
    filteredPluginCount: 1,
    filteredWebAppCount: 1,
    totalWebAppCount: 3,
    webAppsLoading: false,
  });
  assert.equal(resolvedMessage, '已找到 1 款插件和 1 个自定义 Web 应用');

  // When Web Apps finish within the 300ms debounce window, only the true final result is announced once.
  const timer = createMockTimer();
  const emitted: string[] = [];
  const controller = createStatusAnnouncementController({
    timer: timer.adapter,
    onChange: (text) => emitted.push(text),
  });
  controller.update('当前显示 12 款插件', { delayMs: 0 });
  controller.update(loadingMessage, { delayMs: DEFAULT_STATUS_DEBOUNCE_MS });
  controller.update(resolvedMessage, { delayMs: DEFAULT_STATUS_DEBOUNCE_MS });
  assert.deepEqual(emitted, []);
  assert.equal(timer.pending.size, 1);

  const fired = timer.fireNext();
  assert.ok(fired);
  assert.deepEqual(emitted, ['已找到 1 款插件和 1 个自定义 Web 应用']);

  // Only after webAppsLoading is false with still 0 Web App matches do we announce no matching Web Apps.
  assert.equal(
    formatMarketLiveStatusMessage({
      marketVisible: true,
      loading: false,
      errorMessage: null,
      hasActiveSearch: true,
      filteredPluginCount: 1,
      filteredWebAppCount: 0,
      totalWebAppCount: 2,
      webAppsLoading: false,
    }),
    '已找到 1 款插件，暂无匹配的自定义 Web 应用',
  );

  controller.dispose();
});

test('formatMarketLiveStatusMessage covers unified search, Web-App-only matches, empty results, and categories', () => {
  // Silent while hidden, loading, or showing an error alert.
  assert.equal(
    formatMarketLiveStatusMessage({
      marketVisible: false,
      loading: false,
      errorMessage: null,
      hasActiveSearch: true,
      filteredPluginCount: 1,
      filteredWebAppCount: 0,
      totalWebAppCount: 0,
      webAppsLoading: false,
    }),
    '',
  );
  assert.equal(
    formatMarketLiveStatusMessage({
      marketVisible: true,
      loading: true,
      errorMessage: null,
      hasActiveSearch: false,
      filteredPluginCount: 0,
      filteredWebAppCount: 0,
      totalWebAppCount: 0,
      webAppsLoading: false,
    }),
    '',
  );
  assert.equal(
    formatMarketLiveStatusMessage({
      marketVisible: true,
      loading: false,
      errorMessage: '网络错误',
      hasActiveSearch: false,
      filteredPluginCount: 0,
      filteredWebAppCount: 0,
      totalWebAppCount: 0,
      webAppsLoading: false,
    }),
    '',
  );

  // Web-App-only match: resolveMarketEmptyDisplayState returns 'none', but status region announces match count.
  assert.equal(
    resolveMarketEmptyDisplayState({
      catalogLoading: false,
      webAppsLoading: false,
      filteredPluginCount: 0,
      filteredWebAppCount: 2,
      hasActiveSearch: true,
    }),
    'none',
  );
  assert.equal(
    formatMarketLiveStatusMessage({
      marketVisible: true,
      loading: false,
      errorMessage: null,
      hasActiveSearch: true,
      filteredPluginCount: 0,
      filteredWebAppCount: 2,
      totalWebAppCount: 3,
      webAppsLoading: false,
    }),
    '未找到匹配插件，已匹配 2 个自定义 Web 应用',
  );

  // Unified search matching both plugins and Web Apps.
  assert.equal(
    formatMarketLiveStatusMessage({
      marketVisible: true,
      loading: false,
      errorMessage: null,
      hasActiveSearch: true,
      filteredPluginCount: 3,
      filteredWebAppCount: 1,
      totalWebAppCount: 2,
      webAppsLoading: false,
    }),
    '已找到 3 款插件和 1 个自定义 Web 应用',
  );

  // Empty search (0 plugins and 0 Web Apps).
  assert.equal(
    formatMarketLiveStatusMessage({
      marketVisible: true,
      loading: false,
      errorMessage: null,
      hasActiveSearch: true,
      filteredPluginCount: 0,
      filteredWebAppCount: 0,
      totalWebAppCount: 2,
      webAppsLoading: false,
    }),
    '没有找到匹配的插件或自定义 Web 应用。',
  );

  // Category browsing.
  assert.equal(
    formatMarketLiveStatusMessage({
      marketVisible: true,
      loading: false,
      errorMessage: null,
      hasActiveSearch: false,
      filteredPluginCount: 4,
      filteredWebAppCount: 2,
      totalWebAppCount: 2,
      webAppsLoading: false,
      activeCategoryLabel: '下载工具',
    }),
    '下载工具分类共显示 4 款插件',
  );
  assert.equal(
    formatMarketLiveStatusMessage({
      marketVisible: true,
      loading: false,
      errorMessage: null,
      hasActiveSearch: false,
      filteredPluginCount: 12,
      filteredWebAppCount: 2,
      totalWebAppCount: 2,
      webAppsLoading: false,
      activeCategoryLabel: '全部',
    }),
    '当前显示 12 款插件',
  );
});

test('formatOfficialAppsMonitorAnnouncement summarizes abnormal and normal counts concisely', () => {
  assert.equal(formatOfficialAppsMonitorAnnouncement({ abnormalCount: 0, normalCount: 0 }), '');
  assert.equal(
    formatOfficialAppsMonitorAnnouncement({ abnormalCount: 0, normalCount: 4 }),
    '其他应用监测：4 个应用正常运行',
  );
  assert.equal(
    formatOfficialAppsMonitorAnnouncement({ abnormalCount: 2, normalCount: 0 }),
    '其他应用监测：2 个应用异常',
  );
  assert.equal(
    formatOfficialAppsMonitorAnnouncement({ abnormalCount: 1, normalCount: 3 }),
    '其他应用监测：1 个应用异常，3 个应用正常运行',
  );
});

test('LiveStatusRegion, OfficialAppsMonitor, and WebAppSection render expected ARIA live region structure', () => {
  const regionHtml = renderToStaticMarkup(
    React.createElement(LiveStatusRegion, {
      message: '',
      testId: 'market-live-status',
    }),
  );
  assert.match(regionHtml, /class="hg-sr-only"/);
  assert.match(regionHtml, /role="status"/);
  assert.match(regionHtml, /aria-live="polite"/);
  assert.match(regionHtml, /aria-atomic="true"/);
  assert.match(regionHtml, /data-testid="market-live-status"/);

  const sampleOfficialApps: OfficialAppItem[] = [
    { id: 'sys-1', name: '相册', status: 'running', healthy: true, installed: true, system: true },
    { id: 'sys-2', name: '迅雷', status: 'stopped', healthy: false, installed: true, system: false },
  ];
  const monitorHtml = renderToStaticMarkup(
    React.createElement(OfficialAppsMonitor, { apps: sampleOfficialApps }),
  );
  // Outer section must not carry aria-live.
  const sectionOpenTag = monitorHtml.match(/<section[^>]*>/)?.[0] ?? '';
  assert.ok(sectionOpenTag.includes('data-testid="official-apps-monitor"'));
  assert.ok(!sectionOpenTag.includes('aria-live='));
  // Persistent LiveStatusRegion inside OfficialAppsMonitor starts empty on initial mount.
  assert.match(
    monitorHtml,
    /<div class="hg-sr-only" role="status" aria-live="polite" aria-atomic="true" data-testid="official-apps-live-status"><\/div>/,
  );

  // WebAppSection keeps section sub-copy as plain visual text with no duplicate live region.
  const sampleWebApps: WebAppCardItem[] = [
    {
      id: 1,
      key: 'xmhubweb12001',
      name: 'Portainer',
      summary: 'Docker 管理',
      target: { scheme: 'http', port: 9000, entryPath: '/', tlsInsecure: false },
      openMode: 'proxy_direct',
      sendForwardedPrefix: false,
      autoRedirectOnLan: false,
      container: { name: 'portainer', image: 'portainer/portainer-ce', composeProject: null },
      iconVersion: 1,
      pinned: false,
      iconUrl: '',
      nativeProjectionUrl: null,
      lanProxyPreviewUrl: '/apps/xmhubweb12001/',
      createdAt: 1700000000,
      updatedAt: 1700000000,
    },
  ];
  const webAppHtml = renderToStaticMarkup(
    React.createElement(WebAppSection, {
      apps: sampleWebApps,
      totalCount: 1,
      searchQuery: 'portainer',
      loading: false,
      busyKey: null,
      hostChannel: 'lan_browser',
      hubUrl: (p: string) => `/${p}`,
      onAddCard: () => undefined,
      onEditCard: () => undefined,
      onTogglePin: async () => undefined,
      onDeleteCard: async () => true,
    }),
  );
  assert.ok(!webAppHtml.includes('aria-live='));
  assert.ok(!webAppHtml.includes('role="status"'));
});
