import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import type {
  BatchUpdateSnapshot,
  BatchUpdateStatus,
  PluginUpdateItem,
  UnifiedUpdateEntry,
  UpdateCenterSnapshot,
} from '../lib/updateCenterState';

registerHooks({
  load(url, context, nextLoad) {
    if (url.includes('.svg')) {
      return {
        format: 'module',
        shortCircuit: true,
        source: 'export default "data:image/svg+xml,";',
      };
    }
    return nextLoad(url, context);
  },
});

const dialogModulePromise = import('./UpdateCenterDialog');

function makePlugin(overrides: Partial<PluginUpdateItem> = {}): PluginUpdateItem {
  return {
    targetKey: 'plugin:nvr',
    id: 'nvr',
    name: 'NVR 录像',
    icon: '',
    categoryLabel: '影音',
    installedVersion: '1.1.0',
    latestVersion: '1.2.0',
    sourceId: 'official',
    sourceName: '内置第一方源',
    hasUpdate: true,
    ignored: false,
    ignoreRule: null,
    eligible: true,
    ineligibleReason: '',
    requiresHubUpgrade: false,
    canCheck: true,
    ...overrides,
  };
}

function makeSnapshot(overrides: Partial<UpdateCenterSnapshot> = {}): UpdateCenterSnapshot {
  return {
    checking: false,
    lastCheckedAt: 1760000000,
    badgeCount: 2,
    sourceError: null,
    hub: {
      targetKey: 'hub',
      id: 'hub',
      name: 'Hub 本体',
      currentVersion: '1.5.0',
      latestVersion: '1.5.1',
      status: 'available',
      message: '',
      hasUpdate: true,
      ignored: false,
      ignoreRule: null,
      eligible: true,
      ineligibleReason: '',
      canCheck: true,
    },
    plugins: [makePlugin()],
    batch: null,
    auto: null,
    ...overrides,
  };
}

function makeBatch(
  status: BatchUpdateStatus,
  overrides: Partial<BatchUpdateSnapshot> = {},
): BatchUpdateSnapshot {
  return {
    batchId: 'batch-1',
    status,
    createdAt: 1760000000,
    updatedAt: 1760000010,
    finishedAt: status === 'running' || status === 'waiting_hub_restart' ? null : 1760000020,
    cancelRequested: false,
    currentTarget: status === 'running' ? 'plugin:nvr' : null,
    hubFromVersion: '1.5.0',
    hubTargetVersion: '1.5.1',
    items: [
      {
        targetKey: 'hub',
        targetType: 'hub',
        targetId: 'hub',
        name: 'Hub 本体',
        sourceId: 'official',
        sourceName: '内置第一方源',
        fromVersion: '1.5.0',
        toVersion: '1.5.1',
        status: status === 'waiting_hub_restart' ? 'waiting_restart' : 'succeeded',
        stage: status === 'waiting_hub_restart' ? '等待重启' : '已完成',
        detail: '',
        percent: status === 'waiting_hub_restart' ? 50 : 100,
        progressMode: 'determinate',
      },
      {
        targetKey: 'plugin:nvr',
        targetType: 'plugin',
        targetId: 'nvr',
        name: 'NVR 录像',
        sourceId: 'official',
        sourceName: '内置第一方源',
        fromVersion: '1.1.0',
        toVersion: '1.2.0',
        status:
          status === 'running'
            ? 'running'
            : status === 'waiting_hub_restart'
              ? 'queued'
              : status === 'completed'
                ? 'succeeded'
                : status === 'cancelled'
                  ? 'cancelled'
                  : 'failed',
        stage:
          status === 'running'
            ? '下载中'
            : status === 'failed'
              ? '失败'
              : '',
        detail: '',
        percent: status === 'running' ? 45 : status === 'completed' ? 100 : null,
        progressMode: 'determinate',
        error: status === 'failed' ? '校验包签名失败' : null,
      },
    ],
    ...overrides,
  };
}

async function renderDialog(
  snapshot: UpdateCenterSnapshot,
  extraProps: Partial<{
    batchBusy: boolean;
    reconnectingHub: boolean;
  }> = {},
): Promise<string> {
  const { UpdateCenterDialog } = await dialogModulePromise;
  return renderToStaticMarkup(
    React.createElement(UpdateCenterDialog, {
      snapshot,
      checkingAll: false,
      checkingTargetKey: null,
      ignoringTargetKey: null,
      batchBusy: extraProps.batchBusy ?? false,
      reconnectingHub: extraProps.reconnectingHub ?? false,
      iconUrl: (relPath: string) => relPath,
      onCheckAll: async () => {},
      onCheckSingle: async () => {},
      onSetIgnore: async () => {},
      onStartBatch: async () => {},
      onCancelBatch: async () => {},
      onUpdateAutoConfig: async () => {},
      autoSaving: false,
      autoError: '',
      onClose: () => {},
    }),
  );
}

function extractBatchBanner(html: string): string {
  const start = html.indexOf('data-testid="hg-uc-batch-banner"');
  assert.ok(start >= 0, 'Expected hg-uc-batch-banner in rendered markup');
  const end = html.indexOf('class="hg-uc-tabs-wrap"', start);
  assert.ok(end > start, 'Expected hg-uc-tabs-wrap after hg-uc-batch-banner');
  return html.slice(start, end);
}

test('batch banner uses role="status" with aria-atomic="true" for non-failure states and keeps progress outside live regions', async () => {
  const cases: Array<{ status: BatchUpdateStatus; expectedHeading: string }> = [
    { status: 'running', expectedHeading: '批量更新执行中' },
    { status: 'waiting_hub_restart', expectedHeading: '正在升级 Hub 本体并等待重启续跑' },
    { status: 'completed', expectedHeading: '最近一次批量更新已完成' },
    { status: 'cancelled', expectedHeading: '批量更新已取消' },
  ];

  for (const { status, expectedHeading } of cases) {
    const html = await renderDialog(makeSnapshot({ batch: makeBatch(status) }));
    const banner = extractBatchBanner(html);
    const statusMatch = banner.match(
      /<div class="hg-uc-batch-head" role="status" aria-atomic="true">([\s\S]*?)<\/div>/,
    );
    assert.ok(statusMatch, `Expected role="status" heading for status=${status}`);
    assert.ok(
      statusMatch[1].includes(expectedHeading),
      `Expected heading "${expectedHeading}" inside role="status" for status=${status}`,
    );
    assert.doesNotMatch(banner, /role="alert"/, `Did not expect role="alert" for status=${status}`);
    assert.doesNotMatch(
      statusMatch[1],
      /role="progressbar"/,
      `ProgressBar must stay outside role="status" for status=${status}`,
    );
    assert.doesNotMatch(
      statusMatch[1],
      /45%/,
      `Per-item percentage text must stay outside role="status" for status=${status}`,
    );
  }
});

test('failed batch banner mounts role="alert" with failure headline and per-item errors while keeping progress outside', async () => {
  const failedBatch = makeBatch('failed', {
    items: [
      makeBatch('failed').items[0],
      makeBatch('failed').items[1],
      {
        targetKey: 'plugin:webdav',
        targetType: 'plugin',
        targetId: 'webdav',
        name: 'WebDAV',
        sourceId: 'official',
        sourceName: '内置第一方源',
        fromVersion: '0.2.0',
        toVersion: '0.3.0',
        status: 'interrupted',
        stage: '已中断',
        detail: '',
        percent: null,
        progressMode: 'determinate',
        error: '更新进程被中断',
      },
    ],
  });

  const html = await renderDialog(makeSnapshot({ batch: failedBatch }));
  const banner = extractBatchBanner(html);

  assert.doesNotMatch(
    banner,
    /role="status"/,
    'Failed batch banner should not render role="status" on the heading',
  );
  const alertMatch = banner.match(
    /<div class="hg-sr-only" role="alert" aria-atomic="true" data-testid="hg-uc-batch-alert">([\s\S]*?)<\/div>/,
  );
  assert.ok(alertMatch, 'Expected mounted role="alert" region inside failed batch banner');
  assert.ok(alertMatch[1].includes('批量更新未全部完成'));
  assert.ok(alertMatch[1].includes('NVR 录像：校验包签名失败'));
  assert.ok(alertMatch[1].includes('WebDAV：更新进程被中断'));
  assert.doesNotMatch(alertMatch[1], /role="progressbar"/);
  assert.match(banner, /data-testid="hg-uc-batch-error-plugin:nvr"[^>]*>校验包签名失败<\/div>/);
  assert.match(banner, /data-testid="hg-uc-batch-error-plugin:webdav"[^>]*>更新进程被中断<\/div>/);
});

test('requiresHubUpgrade renders inline guidance and uses aria-disabled + aria-describedby without title', async () => {
  const html = await renderDialog(
    makeSnapshot({
      plugins: [
        makePlugin({ targetKey: 'plugin:nvr', id: 'nvr', name: 'NVR 录像', requiresHubUpgrade: true }),
        makePlugin({ targetKey: 'plugin:webdav', id: 'webdav', name: 'WebDAV', requiresHubUpgrade: false }),
      ],
    }),
  );

  const nvrStart = html.indexOf('data-testid="hg-uc-row-plugin:nvr"');
  const webdavStart = html.indexOf('data-testid="hg-uc-row-plugin:webdav"');
  assert.ok(nvrStart >= 0 && webdavStart > nvrStart);
  const nvrRow = html.slice(nvrStart, webdavStart);
  const webdavRow = html.slice(webdavStart, html.indexOf('</section>', webdavStart));

  assert.match(
    nvrRow,
    /<div id="hg-uc-hub-req-plugin:nvr" class="hg-uc-row-warn">需先更新 Hub 或与 Hub 一并勾选批量更新<\/div>/,
  );
  const nvrButtonMatch = nvrRow.match(/<button[^>]*class="hg-btn hg-btn-primary hg-btn-sm"[^>]*>更新<\/button>/);
  assert.ok(nvrButtonMatch, 'Expected per-row update button for requiresHubUpgrade plugin');
  assert.match(nvrButtonMatch[0], /aria-disabled="true"/);
  assert.match(nvrButtonMatch[0], /aria-describedby="hg-uc-hub-req-plugin:nvr"/);
  assert.doesNotMatch(nvrButtonMatch[0], /\sdisabled=/);
  assert.doesNotMatch(nvrButtonMatch[0], /\stitle=/);

  assert.doesNotMatch(webdavRow, /hg-uc-hub-req-plugin:webdav/);
  const webdavButtonMatch = webdavRow.match(/<button[^>]*class="hg-btn hg-btn-primary hg-btn-sm"[^>]*>更新<\/button>/);
  assert.ok(webdavButtonMatch, 'Expected per-row update button for normal plugin');
  assert.doesNotMatch(webdavButtonMatch[0], /aria-disabled=/);
  assert.doesNotMatch(webdavButtonMatch[0], /aria-describedby=/);
  assert.doesNotMatch(webdavButtonMatch[0], /\stitle=/);
});

test('transient locks keep per-row update button natively disabled even when requiresHubUpgrade is true', async () => {
  const lockedCases = [
    { label: 'activeBatch', snap: makeSnapshot({ plugins: [makePlugin({ requiresHubUpgrade: true })], batch: makeBatch('running') }), props: {} },
    { label: 'batchBusy', snap: makeSnapshot({ plugins: [makePlugin({ requiresHubUpgrade: true })] }), props: { batchBusy: true } },
    { label: 'reconnectingHub', snap: makeSnapshot({ plugins: [makePlugin({ requiresHubUpgrade: true })] }), props: { reconnectingHub: true } },
  ];

  for (const item of lockedCases) {
    const html = await renderDialog(item.snap, item.props);
    const rowStart = html.indexOf('data-testid="hg-uc-row-plugin:nvr"');
    const row = html.slice(rowStart, html.indexOf('</section>', rowStart));
    const buttonMatch = row.match(/<button[^>]*class="hg-btn hg-btn-primary hg-btn-sm"[^>]*>更新<\/button>/);
    assert.ok(buttonMatch, `Expected update button for ${item.label}`);
    assert.match(buttonMatch[0], /\sdisabled=""/, `Expected native disabled for ${item.label}`);
  }
});

test('triggerRowUpdate is a no-op when requiresHubUpgrade is true and triggers otherwise', async () => {
  const { triggerRowUpdate } = await dialogModulePromise;
  const triggered: string[][] = [];

  const blockedEntry: UnifiedUpdateEntry = {
    kind: 'plugin',
    item: makePlugin({ targetKey: 'plugin:nvr', requiresHubUpgrade: true }),
  };
  assert.equal(triggerRowUpdate(blockedEntry, (targets) => triggered.push(targets)), false);
  assert.equal(triggered.length, 0);

  const normalEntry: UnifiedUpdateEntry = {
    kind: 'plugin',
    item: makePlugin({ targetKey: 'plugin:webdav', requiresHubUpgrade: false }),
  };
  assert.equal(triggerRowUpdate(normalEntry, (targets) => triggered.push(targets)), true);
  assert.deepEqual(triggered, [['plugin:webdav']]);
});
