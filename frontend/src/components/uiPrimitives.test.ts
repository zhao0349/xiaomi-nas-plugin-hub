import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { FolderBrowserModal } from './FolderBrowserModal.tsx';
import { XiaomiAccountLoginModal } from './XiaomiAccountLoginModal.tsx';

test('labeled buttons use SrOnly context spans and count badges hide decorative text from AT', async () => {
  const { SrOnly } = await import('./SrOnly');
  const { CountBadge } = await import('./CountBadge');
  const { PluginCard } = await import('./PluginCard');
  const { WebAppSection } = await import('./WebAppSection');
  const { OfficialAppsMonitor } = await import('./OfficialAppsMonitor');
  const { NvrTimelineBar } = await import('../../../adapters/nvr/frontend/components/NvrTimelineBar');

  assert.equal(renderToStaticMarkup(React.createElement(SrOnly, null, '：测试')), '<span class="hg-sr-only">：测试</span>');
  assert.equal(renderToStaticMarkup(React.createElement(CountBadge, { text: '' })), '');
  assert.equal(
    renderToStaticMarkup(React.createElement(CountBadge, { text: '99+', tone: 'danger', testId: 'badge-test' })),
    '<span class="hg-notif-badge is-danger hg-tabular-nums" aria-hidden="true" data-testid="badge-test">99+</span>',
  );

  const noop = () => undefined;
  const noopAsync = async () => undefined;
  const managedPkg = {
    id: 'dockerctl',
    name: 'Docker 控制台',
    category: 'container',
    description: 'desc',
    version: '1.0.0',
    installedVersion: '1.0.0',
    status: 'installed',
    managed: true,
    entryUrl: '/api/plugins/dockerctl/',
    projectedToOfficialMarket: false,
  } as unknown as Parameters<typeof PluginCard>[0]['pkg'];
  const cardHtml = renderToStaticMarkup(React.createElement(PluginCard, {
    pkg: managedPkg,
    iconUrl: './icon.png',
    busyAction: null,
    onCancelDownload: noopAsync,
    onInstallOrUpdate: noop,
    onRequestUninstall: noop,
    onToggleProjection: noop,
    onOpenPlugin: noop,
    onOpenInfo: noop,
    onShowSignature: noop,
  }));
  const openBtn = cardHtml.match(/<button[^>]*hg-btn-open-main[^>]*>.*?<\/button>/)?.[0] ?? '';
  assert.doesNotMatch(openBtn, /\baria-label=/);
  assert.ok(openBtn.includes('<span>打开插件</span><span class="hg-sr-only">：Docker 控制台</span>'));

  const externalPkg = {
    ...managedPkg,
    id: 'extdemo',
    name: '外部插件',
    status: 'external',
    managed: false,
  } as unknown as Parameters<typeof PluginCard>[0]['pkg'];
  const extHtml = renderToStaticMarkup(React.createElement(PluginCard, {
    pkg: externalPkg,
    iconUrl: './icon.png',
    busyAction: null,
    onCancelDownload: noopAsync,
    onInstallOrUpdate: noop,
    onRequestUninstall: noop,
    onToggleProjection: noop,
    onOpenPlugin: noop,
    onOpenInfo: noop,
    onShowSignature: noop,
  }));
  assert.doesNotMatch(extHtml, /aria-label="打开外部已安装插件/);
  assert.doesNotMatch(extHtml, /aria-label="查看 外部插件 插件信息"/);
  assert.ok(extHtml.includes('<span>打开插件</span><span class="hg-sr-only">：外部已安装插件 外部插件</span>'));
  assert.ok(extHtml.includes('<span>插件信息</span><span class="hg-sr-only">：外部插件</span>'));

  const prevWindow = (globalThis as { window?: unknown }).window;
  (globalThis as { window?: unknown }).window = { location: { hostname: '192.0.2.10' } };
  let webAppHtml = '';
  try {
    webAppHtml = renderToStaticMarkup(React.createElement(WebAppSection, {
      apps: [{
        key: 'jellyfin',
        name: 'Jellyfin',
        description: 'Media',
        category: 'media',
        openMode: 'lan_direct',
        pinned: false,
        target: { host: '127.0.0.1', port: 8096, scheme: 'http', entryPath: '/' },
      } as unknown as Parameters<typeof WebAppSection>[0]['apps'][number]],
      loading: false,
      busyKey: null,
      hostChannel: 'lan_browser',
      hubUrl: (p: string) => p,
      onAddCard: noop,
      onEditCard: noop,
      onTogglePin: noopAsync,
      onDeleteCard: async () => true,
    }));
  } finally {
    if (prevWindow === undefined) {
      delete (globalThis as { window?: unknown }).window;
    } else {
      (globalThis as { window?: unknown }).window = prevWindow;
    }
  }
  assert.doesNotMatch(webAppHtml, /aria-label="局域网直连打开/);
  assert.ok(webAppHtml.includes('<span>局域网打开</span><span class="hg-sr-only">：Jellyfin</span>'));

  const folderHtml = renderToStaticMarkup(React.createElement(FolderBrowserModal, {
    modalId: 'a11y-copy',
    title: '选择目录',
    storageLabel: 'NAS',
    directories: ['/nas/pool0/u10001/data'],
    initialPath: '/nas/pool0/u10001/data',
    onCancel: noop,
    onConfirm: noop,
  }));
  const copyBtn = folderHtml.match(/<button[^>]*data-testid="folder-browser-copy-btn"[^>]*>.*?<\/button>/)?.[0] ?? '';
  assert.match(copyBtn, /\baria-label="复制路径（当前目录）"/);
  assert.ok(copyBtn.includes('<span class="hg-folder-btn-label">复制路径</span>'));
  assert.doesNotMatch(copyBtn, /hg-sr-only/);

  const monitorHtml = renderToStaticMarkup(React.createElement(OfficialAppsMonitor, {
    apps: [
      { id: 'xunlei', name: '迅雷下载', status: 'running' },
      { id: 'baidunetdisk', name: '百度网盘', status: 'running' },
    ],
  }));
  const triggerBtn = monitorHtml.match(/<button[^>]*data-testid="official-apps-normal-trigger"[^>]*>.*?<\/button>/)?.[0] ?? '';
  assert.doesNotMatch(triggerBtn, /\baria-label=/);
  assert.ok(triggerBtn.includes('<span data-testid="official-apps-normal-count">+2</span><span class="hg-sr-only"> 个正常运行中的应用，点击查看列表</span>'));

  const timelineHtml = renderToStaticMarkup(React.createElement(NvrTimelineBar, {
    timeMs: Date.parse('2026-04-21T10:00:00Z'),
    selectedDate: '2026-04-21',
    deviceToday: '2026-04-21',
    recordedDays: ['2026-04-21'],
    bounds: { firstStart: '2026-04-21T00:00:00Z', lastEnd: '2026-04-21T12:00:00Z' },
    cacheKey: 'cam1',
    loadCoverage: async () => [],
    onSelectDate: noop,
    onSeek: noop,
    onLatest: noop,
  }));
  const dateBtn = timelineHtml.match(/<button[^>]*data-date="2026-04-21"[^>]*>.*?<\/button>/)?.[0] ?? '';
  assert.doesNotMatch(dateBtn, /\baria-label=/);
  assert.match(dateBtn, /<span>[^<]+<\/span><b>21<\/b><span class="hg-sr-only">（2026-04-21，有录像）<\/span>/);
});

test('SegmentedControl defaults to radiogroup and links tablist tabs to tabpanels with deterministic IDs', async () => {
  const {
    SegmentedControl,
    SegmentedTabPanel,
    segmentedPanelId,
    segmentedTabId,
  } = await import('./SegmentedControl');
  const noop = () => {};

  const radioHtml = renderToStaticMarkup(React.createElement(SegmentedControl, {
    ariaLabel: '状态筛选',
    value: 'all',
    onChange: noop,
    options: [
      { id: 'all', label: '全部' },
      { id: 'active', label: '进行中' },
    ],
  }));
  assert.match(radioHtml, /role="radiogroup"/);
  assert.match(radioHtml, /role="radio"[^>]*aria-checked="true"/);
  assert.doesNotMatch(radioHtml, /role="tablist"|role="tab"|aria-controls=/);
  assert.doesNotMatch(radioHtml, /is-equal|is-wrap-compact/);

  const equalHtml = renderToStaticMarkup(React.createElement(SegmentedControl, {
    ariaLabel: '云盘同步方向',
    layout: 'equal',
    wrapOnCompact: true,
    value: 'upload',
    onChange: noop,
    options: [
      { id: 'upload', label: 'NAS → 115 网盘 · 上传' },
      { id: 'download', label: '115 网盘 → NAS · 下载' },
    ],
  }));
  assert.match(equalHtml, /class="hg-segmented is-equal is-wrap-compact"/);
  assert.match(equalHtml, /--hg-segmented-cols:2/);
  assert.match(equalHtml, /role="radiogroup"/);
  assert.match(equalHtml, /role="radio"[^>]*aria-checked="true"/);

  const tabHtml = renderToStaticMarkup(React.createElement(React.Fragment, null,
    React.createElement(SegmentedControl, {
      role: 'tablist',
      idPrefix: 'demo-view',
      ariaLabel: '视图切换',
      value: 'first',
      onChange: noop,
      options: [
        { id: 'first', label: '视图一' },
        { id: 'second', label: '视图二' },
      ],
    }),
    React.createElement(SegmentedTabPanel, { idPrefix: 'demo-view', optionId: 'first' }, '内容一'),
  ));
  assert.match(tabHtml, /role="tablist"/);
  assert.match(tabHtml, new RegExp(`id="${segmentedTabId('demo-view', 'first')}"[^>]*role="tab"[^>]*aria-selected="true"[^>]*aria-controls="${segmentedPanelId('demo-view', 'first')}"`));
  assert.match(tabHtml, new RegExp(`id="${segmentedTabId('demo-view', 'second')}"[^>]*role="tab"[^>]*aria-selected="false"[^>]*aria-controls="${segmentedPanelId('demo-view', 'second')}"`));
  assert.match(tabHtml, new RegExp(`role="tabpanel"[^>]*id="${segmentedPanelId('demo-view', 'first')}"[^>]*aria-labelledby="${segmentedTabId('demo-view', 'first')}"`));

  const loginHtml = renderToStaticMarkup(React.createElement(XiaomiAccountLoginModal, {
    isOpen: true, modalId: 'a11y-login', title: '登录',
    error: '', errorSequence: 0, onClose: noop,
    tabs: [{ id: 'qr', label: '扫码登录' }, { id: 'password', label: '账号密码' }],
    tab: 'qr', onTabChange: noop,
    actions: React.createElement('button', { type: 'button' }, '确认'),
    children: React.createElement('div', null, '二维码区域'),
  }));
  assert.match(loginHtml, /role="tablist"/);
  assert.match(loginHtml, /id="a11y-login-tab-qr"[^>]*role="tab"[^>]*aria-selected="true"[^>]*aria-controls="a11y-login-panel-qr"/);
  assert.match(loginHtml, /id="a11y-login-tab-password"[^>]*role="tab"[^>]*aria-selected="false"[^>]*aria-controls="a11y-login-panel-password"/);
  assert.match(loginHtml, /role="tabpanel"[^>]*id="a11y-login-panel-qr"[^>]*aria-labelledby="a11y-login-tab-qr"/);
  assert.match(loginHtml, /role="tabpanel"[^>]*id="a11y-login-panel-password"[^>]*aria-labelledby="a11y-login-tab-password"[^>]*hidden=""/);
});

test('InteractiveChart exposes horizontal slider role on focusable container and hides decorative SVG', async () => {
  const { InteractiveChart } = await import('../../../adapters/devicemanager/frontend/components/InteractiveChart');
  const t0 = 1700000000000;
  const html = renderToStaticMarkup(React.createElement(InteractiveChart, {
    activeMetric: 'cpuPercent',
    onMetricChange: () => {},
    points: [
      { at: t0, cpuPercent: 18.5, memoryPercent: 45, storagePercent: 61, maxTempCelsius: 40, networkBps: 1024, diskIoBps: 2048 },
      { at: t0 + 60_000, cpuPercent: 34.0, memoryPercent: 46, storagePercent: 61, maxTempCelsius: 41, networkBps: 2048, diskIoBps: 4096 },
    ],
  }));
  assert.match(html, /role="radiogroup"[^>]*aria-label="24 小时历史趋势指标切换"/);
  assert.match(html, /role="slider"[^>]*tabindex="0"[^>]*aria-label="24 小时 CPU 使用率 趋势图，共 2 个采样点"[^>]*aria-orientation="horizontal"[^>]*aria-valuemin="1"[^>]*aria-valuemax="2"[^>]*aria-valuenow="2"[^>]*aria-valuetext="第 2 \/ 2 点/);
  assert.match(html, /<svg id="historySvg"[^>]*aria-hidden="true"/);
  assert.doesNotMatch(html, /role="img"/);
});
