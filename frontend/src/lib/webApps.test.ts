import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { WebAppSection } from '../components/WebAppSection.tsx';
import {
  applyCandidateToDraft,
  applyPresetToDraft,
  applyProbeToDraft,
  buildLanDirectUrl,
  buildWebAppMutationPayload,
  createEmptyWebAppDraft,
  draftFromWebAppCard,
  filterWebAppCards,
  formatOpenModeLabel,
  formatWebAppSectionSubCopy,
  isLocalLanHostname,
  isProxyOpenMode,
  normalizeEntryPathInput,
  resolveMarketEmptyDisplayState,
  validateWebAppDraft,
  type DockerWebCandidate,
  type WebAppCardItem,
  type WebAppPreset,
  type WebAppProbeResult,
} from './webApps.ts';

test('normalizeEntryPathInput validates path bounds and rejects traversal', () => {
  assert.equal(normalizeEntryPathInput(''), '/');
  assert.equal(normalizeEntryPathInput('   '), '/');
  assert.equal(normalizeEntryPathInput('web/index.html'), '/web/index.html');
  assert.equal(normalizeEntryPathInput('/web/'), '/web/');
  assert.equal(normalizeEntryPathInput('/../etc/passwd'), '');
  assert.equal(normalizeEntryPathInput('/a//b'), '');
  assert.equal(normalizeEntryPathInput('/bad\\path'), '');
  assert.equal(normalizeEntryPathInput('/bad?query=1'), '');
  assert.equal(normalizeEntryPathInput('/bad\npath'), '');
});

test('validateWebAppDraft checks name, summary, port range, reservedPorts, and entryPath', () => {
  const base = createEmptyWebAppDraft();
  assert.match(validateWebAppDraft(base) ?? '', /应用名称/);

  base.name = 'Portainer';
  assert.match(validateWebAppDraft(base) ?? '', /端口/);

  base.port = '80';
  assert.match(validateWebAppDraft(base) ?? '', /1024 到 65535/);

  base.port = '18443';
  assert.match(validateWebAppDraft(base, [18119, 18443, 18080]) ?? '', /保留占用/);

  base.port = '9443';
  base.entryPath = '/../secret';
  assert.match(validateWebAppDraft(base, [18119, 18443]) ?? '', /入口路径/);

  base.entryPath = '/';
  base.summary = 'a'.repeat(121);
  assert.match(validateWebAppDraft(base, [18119, 18443]) ?? '', /120 个字符/);

  base.summary = 'Docker 容器与堆栈可视化管理面板';
  assert.equal(validateWebAppDraft(base, [18119, 18443]), null);
});

test('buildWebAppMutationPayload emits canonical nested target matching Hub server contract', () => {
  const draft = {
    ...createEmptyWebAppDraft(),
    name: '  Portainer CE  ',
    summary: '  Docker 管理  ',
    scheme: 'https' as const,
    port: '9443',
    entryPath: 'app/',
    tlsInsecure: true,
    openMode: 'proxy_direct' as const,
    sendForwardedPrefix: true,
    autoRedirectOnLan: false,
    pinned: true,
    container: {
      name: 'portainer',
      image: 'portainer/portainer-ce:latest',
      composeProject: null,
    },
    iconPngBase64: 'AAAA',
    resetIcon: true,
  };

  const createPayload = buildWebAppMutationPayload(draft);
  assert.deepEqual(createPayload, {
    name: 'Portainer CE',
    summary: 'Docker 管理',
    target: {
      scheme: 'https',
      port: 9443,
      entryPath: '/app/',
      tlsInsecure: true,
    },
    openMode: 'proxy_direct',
    sendForwardedPrefix: true,
    autoRedirectOnLan: false,
    pinned: true,
    container: {
      name: 'portainer',
      image: 'portainer/portainer-ce:latest',
      composeProject: null,
    },
    iconPngBase64: 'AAAA',
  });
  assert.equal('key' in createPayload, false);
  assert.equal('resetIcon' in createPayload, false);

  const editResetPayload = buildWebAppMutationPayload(
    { ...draft, scheme: 'http', tlsInsecure: true, iconPngBase64: null, resetIcon: true },
    'xmhubweb12001',
  );
  assert.equal(editResetPayload.key, 'xmhubweb12001');
  assert.equal(editResetPayload.resetIcon, true);
  assert.equal((editResetPayload.target as { tlsInsecure: boolean }).tlsInsecure, false);
  assert.equal('iconPngBase64' in editResetPayload, false);
});

test('applyCandidateToDraft, applyPresetToDraft, and applyProbeToDraft merge safely', () => {
  const presets: WebAppPreset[] = [
    {
      id: 'portainer',
      label: 'Portainer',
      scheme: 'https',
      defaultPort: 9443,
      entryPath: '/',
      tlsInsecure: true,
      recommendedMode: 'proxy_direct',
      sendForwardedPrefix: false,
      summary: 'Docker 容器与堆栈可视化管理面板',
      note: '自签 HTTPS',
    },
  ];
  const candidate: DockerWebCandidate = {
    containerId: 'abc123def456',
    name: '/portainer',
    image: 'portainer/portainer-ce:2.21.0',
    state: 'running',
    status: 'Up 2 hours',
    networkMode: 'bridge',
    composeProject: 'infra',
    composeService: 'portainer',
    ports: [9000, 9443],
    suggestedPort: 9443,
    suggestedScheme: 'https',
    suggestedEntryPath: '/',
    suggestedOpenMode: 'proxy_direct',
    suggestedTlsInsecure: true,
    suggestedSendForwardedPrefix: false,
    presetId: 'portainer',
    presetLabel: 'Portainer',
    presetNote: '自签 HTTPS',
    alreadyLinkedKey: null,
  };

  const fromCand = applyCandidateToDraft(createEmptyWebAppDraft(), candidate, presets);
  assert.equal(fromCand.name, 'Portainer');
  assert.equal(fromCand.summary, 'Docker 容器与堆栈可视化管理面板');
  assert.equal(fromCand.scheme, 'https');
  assert.equal(fromCand.port, '9443');
  assert.equal(fromCand.tlsInsecure, true);
  assert.deepEqual(fromCand.container, {
    name: '/portainer',
    image: 'portainer/portainer-ce:2.21.0',
    composeProject: 'infra',
  });

  const fromPreset = applyPresetToDraft(createEmptyWebAppDraft(), presets[0]);
  assert.equal(fromPreset.container, null);
  assert.equal(fromPreset.port, '9443');

  const probe: WebAppProbeResult = {
    reachable: true,
    statusCode: 200,
    finalPath: '/',
    latencyMs: 12,
    contentType: 'text/html',
    truncated: false,
    redirectBlocked: false,
    title: 'Homebridge UI',
    baseHref: '/',
    heuristicSignals: ['base_href:/'],
    recommendedMode: 'proxy_rewrite_base',
    reason: '检测到 <base href="/">',
    favicon: null,
  };
  const merged = applyProbeToDraft(
    { ...createEmptyWebAppDraft(), name: 'Existing' },
    probe,
    { overwriteName: false, overwriteMode: true },
  );
  assert.equal(merged.name, 'Existing');
  assert.equal(merged.openMode, 'proxy_rewrite_base');

  const overwritten = applyProbeToDraft(createEmptyWebAppDraft(), probe, { overwriteName: true });
  assert.equal(overwritten.name, 'Homebridge UI');
});

test('LAN URL detection, card draft roundtrip, and openMode helpers work cleanly', () => {
  assert.equal(isLocalLanHostname('127.0.0.1'), false);
  assert.equal(isLocalLanHostname('localhost'), false);
  assert.equal(isLocalLanHostname('::1'), false);
  assert.equal(isLocalLanHostname('192.168.31.10'), true);
  assert.equal(isLocalLanHostname('xiaomi-nas.local'), true);

  const card: WebAppCardItem = {
    id: 12001,
    key: 'xmhubweb12001',
    name: 'Jellyfin',
    summary: '影音库',
    target: { scheme: 'http', port: 8096, entryPath: '/web/', tlsInsecure: false },
    openMode: 'redirect',
    sendForwardedPrefix: false,
    autoRedirectOnLan: true,
    container: null,
    iconVersion: 2,
    pinned: true,
    iconUrl: 'catalog/webapp-icons/xmhubweb12001.png?v=2',
    nativeProjectionUrl: '/plugin/10001/xmhubweb12001/index.html#/',
    lanProxyPreviewUrl: null,
    createdAt: 1760000000,
    updatedAt: 1760000000,
  };

  assert.equal(buildLanDirectUrl(card, '127.0.0.1'), null);
  assert.equal(buildLanDirectUrl(card, '192.168.31.88'), 'http://192.168.31.88:8096/web/');
  assert.equal(buildLanDirectUrl(card, 'fd00::10'), 'http://[fd00::10]:8096/web/');

  const roundtrip = draftFromWebAppCard(card);
  assert.equal(roundtrip.port, '8096');
  assert.equal(roundtrip.entryPath, '/web/');
  assert.equal(isProxyOpenMode('proxy_direct'), true);
  assert.equal(isProxyOpenMode('proxy_rewrite_base'), true);
  assert.equal(isProxyOpenMode('redirect'), false);
  assert.equal(formatOpenModeLabel('proxy_direct'), '标准反代');
  assert.equal(formatOpenModeLabel('proxy_rewrite_base'), '重写 <base> 反代');
  assert.equal(formatOpenModeLabel('redirect'), '局域网引导');
});

test('filterWebAppCards matches name, key, summary, container name, and target port', () => {
  const portainer: WebAppCardItem = {
    id: 12001,
    key: 'xmhubweb12001',
    name: 'Portainer',
    summary: 'Docker 容器与堆栈可视化管理面板',
    target: { scheme: 'https', port: 9443, entryPath: '/', tlsInsecure: true },
    openMode: 'proxy_direct',
    sendForwardedPrefix: false,
    autoRedirectOnLan: true,
    container: {
      name: '/portainer-ce',
      image: 'portainer/portainer-ce:latest',
      composeProject: 'infra',
    },
    iconVersion: 1,
    pinned: true,
    iconUrl: 'catalog/webapp-icons/xmhubweb12001.png?v=1',
    nativeProjectionUrl: '/plugin/10001/xmhubweb12001/index.html#/',
    lanProxyPreviewUrl: null,
    createdAt: 1760000000,
    updatedAt: 1760000000,
  };
  const jellyfin: WebAppCardItem = {
    id: 12002,
    key: 'xmhubweb12002',
    name: 'Jellyfin',
    summary: '家庭影音媒体服务器',
    target: { scheme: 'http', port: 8096, entryPath: '/web/', tlsInsecure: false },
    openMode: 'redirect',
    sendForwardedPrefix: false,
    autoRedirectOnLan: true,
    container: null,
    iconVersion: 1,
    pinned: false,
    iconUrl: 'catalog/webapp-icons/xmhubweb12002.png?v=1',
    nativeProjectionUrl: null,
    lanProxyPreviewUrl: null,
    createdAt: 1760000000,
    updatedAt: 1760000000,
  };

  const all = [portainer, jellyfin];
  assert.equal(filterWebAppCards(all, '').length, 2);
  assert.equal(filterWebAppCards(all, '   ').length, 2);
  assert.deepEqual(filterWebAppCards(all, 'portainer').map((item) => item.key), ['xmhubweb12001']);
  assert.deepEqual(filterWebAppCards(all, 'XMHUBWEB12002').map((item) => item.key), ['xmhubweb12002']);
  assert.deepEqual(filterWebAppCards(all, '影音').map((item) => item.key), ['xmhubweb12002']);
  assert.deepEqual(filterWebAppCards(all, 'portainer-ce').map((item) => item.key), ['xmhubweb12001']);
  assert.deepEqual(filterWebAppCards(all, '9443').map((item) => item.key), ['xmhubweb12001']);
  assert.deepEqual(filterWebAppCards(all, '8096').map((item) => item.key), ['xmhubweb12002']);
  assert.deepEqual(filterWebAppCards(all, 'nonexistent-app-xyz'), []);

  const renderSection = (searchQuery?: string) =>
    renderToStaticMarkup(
      React.createElement(WebAppSection, {
        apps: all,
        searchQuery,
        loading: false,
        busyKey: null,
        hostChannel: 'lan_browser',
        hubUrl: (relPath: string) => `./${relPath}`,
        onAddCard: () => undefined,
        onEditCard: () => undefined,
        onTogglePin: async () => undefined,
        onDeleteCard: async () => true,
      }),
    );

  const filteredHtml = renderSection('9443');
  assert.ok(filteredHtml.includes('Portainer'));
  assert.ok(!filteredHtml.includes('Jellyfin'));
  assert.ok(filteredHtml.includes('已匹配 1 / 2 个自定义 Web 应用'));

  const emptySearchHtml = renderSection('no-match-xyz');
  assert.ok(emptySearchHtml.includes('当前搜索下暂无匹配的自定义 Web 应用'));
  assert.ok(!emptySearchHtml.includes('data-testid="webapp-empty-strip"'));
  assert.ok(!emptySearchHtml.includes('data-testid="webapp-search-empty-strip"'));
  assert.ok(!emptySearchHtml.includes('data-testid="webapp-grid"'));
});

test('resolveMarketEmptyDisplayState waits for webAppsLoading before showing search empty state', () => {
  // Active search with 0 plugin matches and 0 Web App matches while Web Apps are still loading -> loading
  assert.equal(
    resolveMarketEmptyDisplayState({
      catalogLoading: false,
      webAppsLoading: true,
      filteredPluginCount: 0,
      filteredWebAppCount: 0,
      hasActiveSearch: true,
    }),
    'loading',
  );

  // Active search with 0 matches after both sources finished loading -> empty
  assert.equal(
    resolveMarketEmptyDisplayState({
      catalogLoading: false,
      webAppsLoading: false,
      filteredPluginCount: 0,
      filteredWebAppCount: 0,
      hasActiveSearch: true,
    }),
    'empty',
  );

  // Active search matching Web Apps (even while refreshing) -> none
  assert.equal(
    resolveMarketEmptyDisplayState({
      catalogLoading: false,
      webAppsLoading: true,
      filteredPluginCount: 0,
      filteredWebAppCount: 1,
      hasActiveSearch: true,
    }),
    'none',
  );

  // Active search matching plugins -> none
  assert.equal(
    resolveMarketEmptyDisplayState({
      catalogLoading: false,
      webAppsLoading: true,
      filteredPluginCount: 2,
      filteredWebAppCount: 0,
      hasActiveSearch: true,
    }),
    'none',
  );

  // No active search (e.g. empty category) -> plugin empty state regardless of webAppsLoading
  assert.equal(
    resolveMarketEmptyDisplayState({
      catalogLoading: false,
      webAppsLoading: true,
      filteredPluginCount: 0,
      filteredWebAppCount: 0,
      hasActiveSearch: false,
    }),
    'empty',
  );
});

test('formatWebAppSectionSubCopy shows loading copy while searching during initial Web App load', () => {
  assert.equal(
    formatWebAppSectionSubCopy({
      hasActiveSearch: true,
      matchedCount: 0,
      totalCount: 0,
      loading: true,
    }),
    '正在读取已保存的自定义 Web 应用卡片…',
  );
  assert.equal(
    formatWebAppSectionSubCopy({
      hasActiveSearch: true,
      matchedCount: 0,
      totalCount: 2,
      loading: false,
    }),
    '当前搜索下暂无匹配的自定义 Web 应用',
  );
  assert.equal(
    formatWebAppSectionSubCopy({
      hasActiveSearch: true,
      matchedCount: 1,
      totalCount: 2,
      loading: false,
    }),
    '已匹配 1 / 2 个自定义 Web 应用',
  );
  assert.equal(
    formatWebAppSectionSubCopy({
      hasActiveSearch: false,
      matchedCount: 0,
      totalCount: 0,
      loading: true,
    }),
    '正在读取已保存的自定义 Web 应用卡片…',
  );
});
