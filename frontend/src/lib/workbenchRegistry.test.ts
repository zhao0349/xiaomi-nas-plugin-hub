import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { resolvePickerPortalTarget } from '../components/AdaptivePicker.tsx';
import { FolderBrowserModal } from '../components/FolderBrowserModal.tsx';
import { XiaomiAccountLoginModal } from '../components/XiaomiAccountLoginModal.tsx';
import {
  isTopTransientModalLayer,
  pushTransientModalLayer,
  removeTransientModalLayer,
} from './modalStack.ts';
import { formatBackendUnavailableMessage } from './workbenchRegistry.ts';
import {
  buildEndpointUrl,
  resolveWorkbenchRuntimeContext,
  setInlineWorkbenchRuntimeContext,
} from './workbenchClient';

test('Routing, workbench client context, Shadow DOM isolation, QR matrix, and independent plugin closures', async () => {
  assert.equal(formatBackendUnavailableMessage('拉取镜像').includes('无法执行'), true);

  let stack = pushTransientModalLayer([], 'webdav-task-modal');
  stack = pushTransientModalLayer(stack, 'webdav-nested');
  assert.equal(isTopTransientModalLayer(stack, 'webdav-task-modal'), false);
  stack = removeTransientModalLayer(stack, 'webdav-nested');
  assert.equal(isTopTransientModalLayer(stack, 'webdav-task-modal'), true);

  const { PLUGIN_SESSION_HEADER_MAP } = await import('./workbenchClient');
  const makeDoc = (tags: Record<string, string>) => ({ querySelector: (s: string) => { const m = s.match(/meta\[name="([^"]+)"\]/); return m && m[1] in tags ? { content: tags[m[1]] } : null; } }) as unknown as Document;
  const winCtx = resolveWorkbenchRuntimeContext('115sync', makeDoc({ 'plugin-base-path': '__COMMUNITY_BASE_PATH__', 'plugin-market-path': '__PLUGIN_MARKET_PATH__', 'csrf-token': 'c1', 'session-token': 's1' }), { pathname: '/C:/plugin/u10001/115sync/index.html' });
  assert.equal(winCtx?.basePath, '/plugin/u10001/115sync');
  const prevWin = (globalThis as { window?: unknown }).window;
  (globalThis as { window?: unknown }).window = {
    location: { pathname: '/C:/plugin/10001/xmhubdockerctl/index.html', protocol: 'file:' },
    __MICRO_APP_ENVIRONMENT__: true,
    __MICRO_APP_PUBLIC_PATH__: 'https://192.168.31.10:443/plugin/10001/xmhubdockerctl/',
  };
  const { WorkbenchShell, isStandaloneWorkbenchDocument, resolveWorkbenchBrandIconUrl } = await import('../workbenches/WorkbenchShell');
  const makeStandDoc = (metaName: string, rootAttr: string, includeHubEngine = false) =>
    ({
      querySelector: (s: string) => {
        if (includeHubEngine && s === 'meta[name="hub-ui-engine"]') return { content: 'react-hyperglass' };
        if (s === `meta[name="${metaName}"]`) return { content: 'react-hyperglass' };
        if (s === rootAttr) return {};
        return null;
      },
    }) as unknown as Document;
  assert.equal(isStandaloneWorkbenchDocument(makeStandDoc('plugin-ui-engine', '[data-workbench-root]')), true);
  assert.equal(isStandaloneWorkbenchDocument(makeStandDoc('m5c-ui-engine', '[data-m5c-workbench-root]')), true);
  assert.equal(isStandaloneWorkbenchDocument(makeStandDoc('plugin-ui-engine', '[data-workbench-root]', true)), false);
  try {
    const projCtx = resolveWorkbenchRuntimeContext(
      'dockerctl',
      makeDoc({ 'plugin-base-path': '__COMMUNITY_BASE_PATH__', 'plugin-market-path': '/plugin/10001/pluginhub/', 'csrf-token': 'c2', 'session-token': 's2' }),
      { pathname: '/C:/plugin/10001/xmhubdockerctl/index.html' },
    );
    assert.equal(projCtx?.basePath, '/plugin/10001/xmhubdockerctl');
    assert.equal(projCtx?.marketPath, '/plugin/10001/pluginhub/');
    assert.equal(projCtx?.assetBase, 'https://192.168.31.10/plugin/10001/xmhubdockerctl/');
    const deskDirectHtml = renderToStaticMarkup(
      React.createElement(WorkbenchShell, {
        meta: { pluginId: 'dockerctl', label: 'Docker 容器管理', subtitle: '测试', icon: 'docker-box', port: 9302 },
        children: React.createElement('div', null, 'body'),
      }),
    );
    assert.ok(!deskDirectHtml.includes('data-testid="workbench-return-market-btn"'));
    assert.ok(
      deskDirectHtml.includes('<img class="hg-brand-logo" src="https://192.168.31.10/plugin/10001/xmhubdockerctl/icon.svg"') &&
        !deskDirectHtml.includes('<span class="hg-brand-logo"'),
    );
    (globalThis as { window?: unknown }).window = {
      location: { pathname: '/plugin/10001/xmhubdockerctl/index.html', protocol: 'https:' },
    };
    const mobileDirectHtml = renderToStaticMarkup(
      React.createElement(WorkbenchShell, {
        meta: { pluginId: 'dockerctl', label: 'Docker 容器管理', subtitle: '测试', icon: 'docker-box', port: 9302 },
        children: React.createElement('div', null, 'body'),
      }),
    );
    assert.ok(mobileDirectHtml.includes('data-testid="workbench-return-market-btn"'));
    assert.ok(
      mobileDirectHtml.includes('<img class="hg-brand-logo" src="/plugin/10001/xmhubdockerctl/icon.svg"') &&
        !mobileDirectHtml.includes('<span class="hg-brand-logo"'),
    );
  } finally {
    if (prevWin === undefined) {
      delete (globalThis as { window?: unknown }).window;
    } else {
      (globalThis as { window?: unknown }).window = prevWin;
    }
  }
  assert.equal(resolveWorkbenchBrandIconUrl('motrix'), './icon.png');
  assert.equal(resolveWorkbenchBrandIconUrl('dockerctl'), './icon.svg');
  assert.equal(resolveWorkbenchRuntimeContext('pcbackup', makeDoc({ 'plugin-base-path': '/apps/../etc' }), { pathname: '/' }), null);
  assert.equal(resolveWorkbenchRuntimeContext('pcbackup', makeDoc({ 'plugin-base-path': '//evil.example/a' }), { pathname: '/' }), null);
  assert.equal(Object.keys(PLUGIN_SESSION_HEADER_MAP).length, 8);

  try {
    setInlineWorkbenchRuntimeContext('dockerctl', { pluginId: 'dockerctl', basePath: '/plugin/10001/pluginhub/apps/dockerctl/', marketPath: '/plugin/10001/pluginhub/', sessionToken: 's', csrfToken: 'c', sessionHeaderName: 'X-Dockerctl-Session', assetBase: 'https://127.0.0.1:24443/plugin/10001/pluginhub/' });
    const res = resolveWorkbenchRuntimeContext('dockerctl');
    assert.equal(buildEndpointUrl(res!.basePath, '/api/overview', res!.assetBase), 'https://127.0.0.1:24443/plugin/10001/pluginhub/apps/dockerctl/api/overview');
  } finally {
    setInlineWorkbenchRuntimeContext('dockerctl', null);
  }

  const { encodeQrMatrix } = await import('./qrSvg');
  const { createHash } = await import('node:crypto');
  assert.equal(encodeQrMatrix(''), null);
  const qr = encodeQrMatrix('https://qrcodeapi.115.com/api/1.0/web/1.0/token?uid=demo-2026');
  assert.ok(qr && qr.length >= 21);
  assert.equal(createHash('sha256').update(qr.map((r) => r.map(Number).join('')).join('\n')).digest('hex'), '41b8151336da64146ec72b1c1c4b2f0fb2199caad3b828f9d1cbcf32a2c365ef');
  const utf8Qr = encodeQrMatrix('小米NAS-登录二维码');
  assert.ok(utf8Qr && utf8Qr.length >= 21 && utf8Qr.every((row) => row.length === utf8Qr.length));
  assert.equal(encodeQrMatrix('中'.repeat(72)), null);

  // Picker portal target resolution & WorkbenchShell static markup rendering
  const fakeShell = {} as Element;
  const fakeBody = {} as HTMLElement;
  assert.equal(
    resolvePickerPortalTarget({
      closest: (sel: string) => (sel === '.hg-app-shell' ? fakeShell : null),
      ownerDocument: { body: fakeBody },
    }),
    fakeShell,
  );
  assert.equal(
    resolvePickerPortalTarget({
      closest: () => null,
      ownerDocument: { body: fakeBody },
    }),
    fakeBody,
  );

  const curDir = path.dirname(fileURLToPath(import.meta.url));
  const dockerWorkbenchSrc = fs.readFileSync(
    path.resolve(curDir, '../workbenches/DockerWorkbench.tsx'),
    'utf8',
  );
  assert.ok(
    dockerWorkbenchSrc.includes("'/api/host-privilege'"),
    "DockerWorkbench missing endpoint '/api/host-privilege'",
  );
  for (const endpoint of [
    '/api/host-privilege/request/init',
    '/api/host-privilege/request/confirm',
    '/api/host-privilege/request/cancel',
    '/api/host-privilege/revoke/init',
    '/api/host-privilege/revoke/cancel',
    '/api/host-privilege/pending/cancel',
  ]) {
    assert.ok(dockerWorkbenchSrc.includes(endpoint), `DockerWorkbench missing endpoint ${endpoint}`);
  }
  assert.ok(
    dockerWorkbenchSrc.includes(
      '我已理解启用后会产生的权限变化，知晓该操作可能带来的风险，并自愿承担由此可能导致的不利后果',
    ),
  );
  assert.ok(!dockerWorkbenchSrc.includes('sshEnableCommand'));
  assert.ok(!dockerWorkbenchSrc.includes('复制 SSH enable 命令'));

  const appSrc = fs.readFileSync(path.resolve(curDir, '../App.tsx'), 'utf8');
  const mainSrc = fs.readFileSync(path.resolve(curDir, '../main.tsx'), 'utf8');
  for (const src of [mainSrc, appSrc]) {
    assert.ok(!src.includes('DeviceManagerApp') && !src.includes('/workbenches/'));
  }
  assert.ok(appSrc.includes('id="lanLogoutBtn"') && appSrc.includes("hubUrl('api/auth/logout')"));

  for (const [pluginId, expectedIcon] of [
    ['webdav', 'icon.svg'],
    ['motrix', 'icon.png'],
  ] as const) {
    const html = renderToStaticMarkup(React.createElement(WorkbenchShell, {
      meta: { pluginId, label: pluginId, icon: 'plugin-backup', port: 18120 },
      onReturn: () => undefined,
      children: null,
    }));
    assert.ok(html.includes('data-testid="workbench-return-market-btn"') && !html.includes('workbench-switcher'));
    assert.ok(
      html.includes(`<img class="hg-brand-logo" src="./${expectedIcon}"`) &&
        !html.includes('<span class="hg-brand-logo"'),
    );
  }
});


test('labeled buttons use SrOnly context spans and count badges hide decorative text from AT', async () => {
  const { SrOnly } = await import('../components/SrOnly');
  const { CountBadge } = await import('../components/CountBadge');
  const { PluginCard } = await import('../components/PluginCard');
  const { WebAppSection } = await import('../components/WebAppSection');
  const { OfficialAppsMonitor } = await import('../components/OfficialAppsMonitor');
  const { NvrTimelineBar } = await import('../workbenches/nvr/NvrTimelineBar');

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
  } = await import('../components/SegmentedControl');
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
  const { InteractiveChart } = await import('../components/InteractiveChart');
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
