import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

test('failedItemRecoveryGuidance covers all known backend error codes and fallback', async () => {
  const { failedItemRecoveryGuidance, formatFailedItemRecoveryHint } = await import(
    './types'
  );
  const knownCodes = [
    'BLOCK_DOWNLOAD_FAILED',
    'BLOCK_HTTP_ERROR',
    'BLOCK_SHA1_MISMATCH',
    'FILE_SHA1_MISMATCH',
    'NETWORK_ERROR',
    'STORAGE_META_FAILED',
    'DOWNLOAD_FAILED',
    'TARGET_NAME_CONFLICT',
    'NOTE_NAME_CONFLICT',
    'TODO_WRITE_FAILED',
    'CONTACT_AVATAR_FAILED',
  ];
  const fallback = failedItemRecoveryGuidance('UNKNOWN_CODE_XYZ');
  assert.ok(fallback.reason.length > 0 && fallback.action.length > 0);
  for (const code of knownCodes) {
    const guidance = failedItemRecoveryGuidance(code);
    assert.ok(guidance.reason.length > 0 && guidance.action.length > 0, `expected guidance for ${code}`);
    assert.notEqual(guidance.reason, fallback.reason, `expected dedicated reason for ${code}`);
    const hint = formatFailedItemRecoveryHint(code);
    assert.match(hint, /^建议操作：/);
    assert.ok(hint.includes(guidance.reason));
    assert.ok(hint.includes(guidance.action));
  }
  assert.equal(
    formatFailedItemRecoveryHint('BLOCK_DOWNLOAD_FAILED'),
    '建议操作：分块下载未完成，请按上方错误详情排查后重试。',
  );
  assert.equal(formatFailedItemRecoveryHint('BLOCK_DOWNLOAD_FAILED').includes('网络超时'), false);
});

test('restoreFailedModalFallbackFocus resolves task card inside ShadowRoot when last failed row disappears and respects other open modals', async () => {
  const { restoreFailedModalFallbackFocus } = await import('./FailedItemsModal');
  const { registerTransientModalLayer } = await import('../../components/useModalKeyboardFocus');

  class FakeShadowRoot {
    host: Record<string, unknown>;
    activeElement: unknown = null;
    hasDialog = false;
    constructor(host: Record<string, unknown>) {
      this.host = host;
    }
    querySelector(selector: string) {
      if (selector === '[role="dialog"][aria-modal="true"]' && this.hasDialog) {
        return { role: 'dialog' };
      }
      return null;
    }
  }

  const prevShadowRoot = (globalThis as Record<string, unknown>).ShadowRoot;
  const prevDocument = (globalThis as Record<string, unknown>).document;

  const body = { tagName: 'BODY' };
  const docElement = { tagName: 'HTML' };
  const host = { tagName: 'DIV', id: 'plugin-shadow-host' };
  const shadowRoot = new FakeShadowRoot(host);
  const fakeDoc = {
    body,
    documentElement: docElement,
    activeElement: body as unknown,
    querySelector: () => null, // Global document cannot see inside ShadowRoot
  };

  (globalThis as Record<string, unknown>).ShadowRoot = FakeShadowRoot;
  (globalThis as Record<string, unknown>).document = fakeDoc;

  try {
    let runBtnFocused = 0;
    const runBtn = {
      id: 'mcb-run-task-task_demo_1',
      isConnected: true,
      ownerDocument: fakeDoc,
      getRootNode: () => shadowRoot,
      focus: () => {
        runBtnFocused += 1;
        shadowRoot.activeElement = runBtn;
        fakeDoc.activeElement = host;
      },
    };
    const card = {
      querySelector: (selector: string) => {
        // Last failed item disappeared -> #mcb-failed-btn-task_demo_1 is gone
        if (selector === '#mcb-failed-btn-task_demo_1:not(:disabled)') return null;
        if (selector === '#mcb-run-task-task_demo_1:not(:disabled)') return runBtn;
        return null;
      },
    };
    const scope = {
      getRootNode: () => shadowRoot,
      querySelector: (selector: string) =>
        selector === '[data-testid="mcb-task-card-task_demo_1"]' ? card : null,
    } as unknown as HTMLElement;

    // 1. Last failed item disappears in ShadowRoot and focus dropped to BODY -> restores to #mcb-run-task-task_demo_1
    shadowRoot.activeElement = null;
    fakeDoc.activeElement = body;
    assert.equal(restoreFailedModalFallbackFocus(scope, 'task_demo_1'), true);
    assert.equal(runBtnFocused, 1);
    assert.equal(shadowRoot.activeElement, runBtn);

    // 2. Focus dropped to ShadowRoot host -> also restores to #mcb-run-task-task_demo_1
    shadowRoot.activeElement = host;
    fakeDoc.activeElement = host;
    assert.equal(restoreFailedModalFallbackFocus(scope, 'task_demo_1'), true);
    assert.equal(runBtnFocused, 2);

    // 3. Another modal opened inside the same ShadowRoot before delayed refresh settles -> must NOT steal focus
    const otherModalInput = { id: 'verify-modal-close-btn' };
    shadowRoot.hasDialog = true;
    shadowRoot.activeElement = otherModalInput;
    assert.equal(restoreFailedModalFallbackFocus(scope, 'task_demo_1'), false);
    assert.equal(runBtnFocused, 2);
    assert.equal(shadowRoot.activeElement, otherModalInput);
    shadowRoot.hasDialog = false;

    // 4. Another transient modal registered in stack -> must NOT steal focus even if focus is temporarily on body
    shadowRoot.activeElement = null;
    fakeDoc.activeElement = body;
    const unregister = registerTransientModalLayer('mcb-verify-modal');
    try {
      assert.equal(restoreFailedModalFallbackFocus(scope, 'task_demo_1'), false);
      assert.equal(runBtnFocused, 2);
    } finally {
      unregister();
    }

    // 5. User already moved focus to another control inside ShadowRoot -> focusIfLost preserves user focus
    const otherCardButton = { id: 'mcb-run-task-task_demo_2' };
    shadowRoot.activeElement = otherCardButton;
    fakeDoc.activeElement = host;
    assert.equal(restoreFailedModalFallbackFocus(scope, 'task_demo_1'), true);
    assert.equal(runBtnFocused, 2);
    assert.equal(shadowRoot.activeElement, otherCardButton);
  } finally {
    if (prevShadowRoot === undefined) {
      delete (globalThis as Record<string, unknown>).ShadowRoot;
    } else {
      (globalThis as Record<string, unknown>).ShadowRoot = prevShadowRoot;
    }
    if (prevDocument === undefined) {
      delete (globalThis as Record<string, unknown>).document;
    } else {
      (globalThis as Record<string, unknown>).document = prevDocument;
    }
  }
});

test('restoreFailedModalFallbackFocus restores Runs origin button or same-row locate button when task card is unmounted', async () => {
  const { restoreFailedModalFallbackFocus } = await import('./FailedItemsModal');
  const { registerTransientModalLayer } = await import('../../components/useModalKeyboardFocus');

  class FakeShadowRoot {
    host: Record<string, unknown>;
    activeElement: unknown = null;
    hasDialog = false;
    constructor(host: Record<string, unknown>) {
      this.host = host;
    }
    querySelector(selector: string) {
      return this.hasDialog && selector === '[role="dialog"][aria-modal="true"]' ? { role: 'dialog' } : null;
    }
  }

  const prevShadowRoot = (globalThis as Record<string, unknown>).ShadowRoot;
  const prevDocument = (globalThis as Record<string, unknown>).document;
  (globalThis as Record<string, unknown>).ShadowRoot = FakeShadowRoot;

  try {
    const body = { tagName: 'BODY' };
    const host = { tagName: 'MCB-HOST' };
    const fakeDoc: {
      body: typeof body;
      documentElement: Record<string, unknown>;
      activeElement: unknown;
      querySelector: (selector: string) => unknown;
    } = {
      body,
      documentElement: { tagName: 'HTML' },
      activeElement: body,
      querySelector: () => null,
    };
    (globalThis as Record<string, unknown>).document = fakeDoc;

    const shadowRoot = new FakeShadowRoot(host);
    let verifyOriginFocused = 0;
    let locateBtnFocused = 0;
    const verifyOriginBtn = {
      isConnected: true,
      ownerDocument: fakeDoc,
      getRootNode: () => shadowRoot,
      focus: () => {
        verifyOriginFocused += 1;
        shadowRoot.activeElement = verifyOriginBtn;
        fakeDoc.activeElement = host;
      },
    };
    const locateBtn = {
      isConnected: true,
      ownerDocument: fakeDoc,
      getRootNode: () => shadowRoot,
      focus: () => {
        locateBtnFocused += 1;
        shadowRoot.activeElement = locateBtn;
        fakeDoc.activeElement = host;
      },
    };

    let originMounted = true;
    const scope = {
      getRootNode: () => shadowRoot,
      querySelector: (selector: string) => {
        if (originMounted && selector === '#mcb-run-verify-btn-run_demo_2:not(:disabled)') {
          return verifyOriginBtn;
        }
        if (selector === '[data-testid="mcb-run-locate-btn-run_demo_2"]:not(:disabled)') {
          return locateBtn;
        }
        if (selector === '[data-testid="mcb-run-locate-btn-run_demo_1"]:not(:disabled)') {
          return locateBtn;
        }
        return null;
      },
    } as unknown as HTMLElement;

    // 1. Runs -> Verify -> Failed -> Close while origin verify button is still mounted -> focuses origin button
    shadowRoot.activeElement = null;
    fakeDoc.activeElement = body;
    assert.equal(
      restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
        runId: 'run_demo_2',
        triggerElementId: 'mcb-run-verify-btn-run_demo_2',
      }),
      true,
    );
    assert.equal(verifyOriginFocused, 1);
    assert.equal(locateBtnFocused, 0);
    assert.equal(shadowRoot.activeElement, verifyOriginBtn);

    // 2. Runs -> Failed -> Confirm Clear unmounts #mcb-run-failed-btn-run_demo_1 -> falls back to same-row locate button
    originMounted = false;
    shadowRoot.activeElement = host;
    fakeDoc.activeElement = host;
    assert.equal(
      restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
        runId: 'run_demo_1',
        triggerElementId: 'mcb-run-failed-btn-run_demo_1',
      }),
      true,
    );
    assert.equal(locateBtnFocused, 1);
    assert.equal(shadowRoot.activeElement, locateBtn);

    // 3. Another modal opened before refresh settles -> must NOT steal focus
    shadowRoot.activeElement = null;
    fakeDoc.activeElement = body;
    const unregister = registerTransientModalLayer('mcb-verify-modal');
    try {
      assert.equal(
        restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
          runId: 'run_demo_1',
          triggerElementId: 'mcb-run-failed-btn-run_demo_1',
        }),
        false,
      );
      assert.equal(locateBtnFocused, 1);
    } finally {
      unregister();
    }

    // 4. User already focused another control -> focusIfLost preserves user focus
    const userFocusedBtn = { id: 'mcb-run-locate-btn-run_demo_3' };
    shadowRoot.activeElement = userFocusedBtn;
    fakeDoc.activeElement = host;
    assert.equal(
      restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
        runId: 'run_demo_1',
        triggerElementId: 'mcb-run-failed-btn-run_demo_1',
      }),
      true,
    );
    assert.equal(locateBtnFocused, 1);
    assert.equal(shadowRoot.activeElement, userFocusedBtn);
  } finally {
    if (prevShadowRoot === undefined) {
      delete (globalThis as Record<string, unknown>).ShadowRoot;
    } else {
      (globalThis as Record<string, unknown>).ShadowRoot = prevShadowRoot;
    }
    if (prevDocument === undefined) {
      delete (globalThis as Record<string, unknown>).document;
    } else {
      (globalThis as Record<string, unknown>).document = prevDocument;
    }
  }
});

test('FailedItemsModal renders disabled danger-subtle clear and primary retry buttons during initial loading state', async () => {
  const { FailedItemsModal } = await import('./FailedItemsModal');
  const html = renderToStaticMarkup(
    React.createElement(FailedItemsModal, {
      task: {
        id: 'task_demo_1',
        name: '主力相册每日备份',
        accountId: 'mi_demo_main',
        accountLabel: '主力小米账号（演示）',
        taskType: 'gallery',
        targetDir: '/nas/pool0/u10001/data/小米云相册',
        selectedAlbumIds: ['1'],
        selectedSharedAlbumIds: [],
        includePrivateAlbum: false,
        privateParentPath: '',
        privateFolderName: '',
        privateHideDot: true,
        privateEffectivePath: '',
        dirPreset: 'album_flat',
        mediaFilter: 'all',
        xmpSidecar: false,
        schedule: 'daily',
        dailyTime: '03:00',
        speedLimitKBps: 0,
        exifBackfillJpeg: false,
        realtimeEnabled: false,
        enabled: true,
        syncedCount: 1520,
        failedCount: 1,
        lastRunAt: 0,
        lastRunStatus: 'partial',
        lastRunMessage: '备份完成（部分失败）：新增 12，跳过 1508，失败 1',
        runtimeState: 'idle',
        progress: null,
      },
      onClose: () => {},
      onSubmitted: () => {},
    }),
  );
  assert.match(html, /正在加载失败文件/);
  assert.match(html, /class="hg-btn hg-btn-danger-subtle"[^>]*disabled=""[^>]*data-testid="mcb-clear-failed-btn"/);
  assert.match(html, /class="hg-btn hg-btn-primary"[^>]*disabled=""[^>]*data-testid="mcb-retry-failed-btn"/);
  assert.doesNotMatch(html, /mcb-clear-failed-confirm/);
});


test('FailedItemsModal renders h3 section headings and links per-item conflict errors via aria-invalid and aria-describedby', async () => {
  const { FailedItemsModal } = await import('./FailedItemsModal');
  const task = {
    id: 'task_demo_1',
    name: '主力相册每日备份',
    accountId: 'mi_demo_main',
    accountLabel: '主力小米账号（演示）',
    taskType: 'gallery' as const,
    targetDir: '/nas/pool0/u10001/data/小米云相册',
    selectedAlbumIds: ['1'],
    selectedSharedAlbumIds: [],
    includePrivateAlbum: false,
    privateParentPath: '',
    privateFolderName: '',
    privateHideDot: true,
    privateEffectivePath: '',
    dirPreset: 'album_flat' as const,
    mediaFilter: 'all' as const,
    xmpSidecar: false,
    schedule: 'daily' as const,
    dailyTime: '03:00',
    speedLimitKBps: 0,
    exifBackfillJpeg: false,
    realtimeEnabled: false,
    enabled: true,
    syncedCount: 1520,
    failedCount: 3,
    lastRunAt: 0,
    lastRunStatus: 'partial',
    lastRunMessage: '备份完成（部分失败）',
    runtimeState: 'idle' as const,
    progress: null,
  };
  const snapshot = {
    items: [
      {
        itemId: 'conflict item with spaces',
        albumId: '1',
        isShared: false,
        fileName: 'dir_clash.jpg',
        relPath: '旅行/dir_clash.jpg',
        errorCode: 'REBUILD_TYPE_CONFLICT',
        errorMessage: '本地目录与云端文件同名',
        attempts: 1,
        updatedAt: 1700000000,
        isRebuildConflict: true,
        allowedDecisions: ['keep_local' as const],
      },
      {
        itemId: 'conflict_supported',
        albumId: '1',
        isShared: false,
        fileName: 'diff.jpg',
        relPath: '旅行/diff.jpg',
        errorCode: 'REBUILD_CONFLICT',
        errorMessage: '本地与云端摘要不同',
        attempts: 1,
        updatedAt: 1700000000,
        isRebuildConflict: true,
        allowedDecisions: ['keep_cloud' as const, 'keep_local' as const, 'keep_both' as const],
      },
      {
        itemId: 'ordinary_1',
        albumId: '1',
        isShared: false,
        fileName: 'timeout.jpg',
        relPath: '旅行/timeout.jpg',
        errorCode: 'NETWORK_TIMEOUT',
        errorMessage: '下载超时',
        attempts: 2,
        updatedAt: 1700000000,
      },
    ],
    conflictCount: 2,
    ordinaryCount: 1,
  };

  // 1. Bulk action unsupported on first conflict item -> h3 headings + linked aria-invalid/aria-describedby
  const invalidHtml = renderToStaticMarkup(
    React.createElement(FailedItemsModal, {
      task,
      initialSnapshot: snapshot,
      initialDefaultAction: 'keep_cloud',
      onClose: () => {},
      onSubmitted: () => {},
    }),
  );
  assert.match(invalidHtml, /<h3 class="mcb-section-heading">重建冲突项（2）<\/h3>/);
  assert.match(invalidHtml, /<h3 class="mcb-section-heading">普通同步失败项（1）<\/h3>/);

  const invalidTriggerMatch = invalidHtml.match(
    /<button[^>]*data-testid="mcb-rebuild-choice-conflict item with spaces-trigger"[^>]*>/,
  );
  assert.ok(invalidTriggerMatch, 'Expected trigger button for unsupported conflict item');
  assert.match(invalidTriggerMatch[0], /aria-invalid="true"/);
  const describedByMatch = invalidTriggerMatch[0].match(/aria-describedby="([^"]+)"/);
  assert.ok(describedByMatch, 'Expected aria-describedby on unsupported conflict trigger');
  const errorId = describedByMatch[1];
  assert.doesNotMatch(errorId, /\s/, 'Error ID must not contain whitespace');
  assert.ok(
    invalidHtml.includes(`<p id="${errorId}" class="mcb-field-error">此项不支持当前批量选择，请指定单项处理方式。</p>`),
    `Expected matching error paragraph with id="${errorId}"`,
  );

  // Supported conflict item omits aria-invalid and aria-describedby
  const supportedTriggerMatch = invalidHtml.match(
    /<button[^>]*data-testid="mcb-rebuild-choice-conflict_supported-trigger"[^>]*>/,
  );
  assert.ok(supportedTriggerMatch, 'Expected trigger button for supported conflict item');
  assert.doesNotMatch(supportedTriggerMatch[0], /aria-invalid=/);
  assert.doesNotMatch(supportedTriggerMatch[0], /aria-describedby=/);

  // 2. Choosing an allowed override removes aria-invalid, aria-describedby, and the per-item error
  const resolvedHtml = renderToStaticMarkup(
    React.createElement(FailedItemsModal, {
      task,
      initialSnapshot: snapshot,
      initialDefaultAction: 'keep_cloud',
      initialOverrides: new Map([['conflict item with spaces', 'keep_local' as const]]),
      onClose: () => {},
      onSubmitted: () => {},
    }),
  );
  const resolvedTriggerMatch = resolvedHtml.match(
    /<button[^>]*data-testid="mcb-rebuild-choice-conflict item with spaces-trigger"[^>]*>/,
  );
  assert.ok(resolvedTriggerMatch, 'Expected trigger button after choosing allowed override');
  assert.doesNotMatch(resolvedTriggerMatch[0], /aria-invalid=/);
  assert.doesNotMatch(resolvedTriggerMatch[0], /aria-describedby=/);
  assert.doesNotMatch(resolvedHtml, /此项不支持当前批量选择，请指定单项处理方式。/);
});


test('restoreFailedModalFallbackFocus falls back to same-row locate button when VerifyModal trigger unmounts after full repair', async () => {
  const { restoreFailedModalFallbackFocus } = await import('./FailedItemsModal');

  const prevDocument = (globalThis as Record<string, unknown>).document;
  try {
    const body = { tagName: 'BODY' };
    const fakeDoc = {
      body,
      documentElement: { tagName: 'HTML' },
      activeElement: body as unknown,
      querySelector: () => null,
    };
    (globalThis as Record<string, unknown>).document = fakeDoc;

    let locateFocused = 0;
    const locateBtn = {
      id: 'mcb-run-locate-btn-run_demo_4',
      isConnected: true,
      ownerDocument: fakeDoc,
      getRootNode: () => fakeDoc,
      focus: () => {
        locateFocused += 1;
        fakeDoc.activeElement = locateBtn;
      },
    };
    const scope = {
      getRootNode: () => fakeDoc,
      querySelector: (selector: string) => {
        if (selector === '[data-testid="mcb-run-locate-btn-run_demo_4"]:not(:disabled)') {
          return locateBtn;
        }
        return null;
      },
    } as unknown as HTMLElement;

    assert.equal(
      restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
        runId: 'run_demo_4',
        triggerElementId: 'mcb-run-verify-btn-run_demo_4',
      }),
      true,
    );
    assert.equal(locateFocused, 1);
    assert.equal(fakeDoc.activeElement, locateBtn);
  } finally {
    if (prevDocument === undefined) {
      delete (globalThis as Record<string, unknown>).document;
    } else {
      (globalThis as Record<string, unknown>).document = prevDocument;
    }
  }
});

test('resolveVerifyModalTriggerElementId prefers stable locate button after runs-sourced submit so delayed refresh unmount keeps focus off BODY', async () => {
  const { resolveVerifyModalTriggerElementId } = await import('./runRecovery');
  const { restoreFailedModalFallbackFocus } = await import('./FailedItemsModal');

  assert.equal(resolveVerifyModalTriggerElementId(null, false), undefined);
  assert.equal(resolveVerifyModalTriggerElementId(null, true), undefined);
  assert.equal(
    resolveVerifyModalTriggerElementId('run_demo_4', false),
    'mcb-run-verify-btn-run_demo_4',
  );
  assert.equal(
    resolveVerifyModalTriggerElementId('run_demo_4', true),
    'mcb-run-locate-btn-run_demo_4',
  );

  const prevDocument = (globalThis as Record<string, unknown>).document;
  try {
    const body = { tagName: 'BODY' };
    const fakeDoc = {
      body,
      documentElement: { tagName: 'HTML' },
      activeElement: body as unknown,
      querySelector: () => null,
    };
    (globalThis as Record<string, unknown>).document = fakeDoc;

    let verifyMounted = true;
    const verifyBtn = {
      id: 'mcb-run-verify-btn-run_demo_4',
      get isConnected() {
        return verifyMounted;
      },
      ownerDocument: fakeDoc,
      getRootNode: () => fakeDoc,
      focus: () => {
        fakeDoc.activeElement = verifyBtn;
      },
    };
    const locateBtn = {
      id: 'mcb-run-locate-btn-run_demo_4',
      isConnected: true,
      ownerDocument: fakeDoc,
      getRootNode: () => fakeDoc,
      focus: () => {
        fakeDoc.activeElement = locateBtn;
      },
    };
    const otherBtn = {
      id: 'mcb-refresh-btn',
      isConnected: true,
      ownerDocument: fakeDoc,
      getRootNode: () => fakeDoc,
      focus: () => {
        fakeDoc.activeElement = otherBtn;
      },
    };
    const scope = {
      getRootNode: () => fakeDoc,
      querySelector: (selector: string) => {
        if (selector === '#mcb-run-verify-btn-run_demo_4:not(:disabled)') {
          return verifyMounted ? verifyBtn : null;
        }
        if (
          selector === '#mcb-run-locate-btn-run_demo_4:not(:disabled)' ||
          selector === '[data-testid="mcb-run-locate-btn-run_demo_4"]:not(:disabled)'
        ) {
          return locateBtn;
        }
        return null;
      },
    } as unknown as HTMLElement;

    // Closing without submitting restores to the original verify button while it is still mounted.
    assert.equal(
      restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
        runId: 'run_demo_4',
        triggerElementId: resolveVerifyModalTriggerElementId('run_demo_4', false),
      }),
      true,
    );
    assert.equal(fakeDoc.activeElement, verifyBtn);

    // Closing after submitting repair while refreshState(true) is still in-flight (verifyBtn still mounted)
    // lands directly on the stable locate button, so delayed refresh unmounting verifyBtn never drops focus to BODY.
    fakeDoc.activeElement = body;
    assert.equal(
      restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
        runId: 'run_demo_4',
        triggerElementId: resolveVerifyModalTriggerElementId('run_demo_4', true),
      }),
      true,
    );
    assert.equal(fakeDoc.activeElement, locateBtn);

    // Simulate delayed refreshState(true) completing and unmounting verifyBtn.
    verifyMounted = false;
    if (fakeDoc.activeElement === verifyBtn) {
      fakeDoc.activeElement = body;
    }
    assert.equal(fakeDoc.activeElement, locateBtn);

    // If the user actively moved focus elsewhere, fallback recovery does not steal focus.
    fakeDoc.activeElement = otherBtn;
    restoreFailedModalFallbackFocus(scope, 'task_demo_1', {
      runId: 'run_demo_4',
      triggerElementId: resolveVerifyModalTriggerElementId('run_demo_4', true),
    });
    assert.equal(fakeDoc.activeElement, otherBtn);
  } finally {
    if (prevDocument === undefined) {
      delete (globalThis as Record<string, unknown>).document;
    } else {
      (globalThis as Record<string, unknown>).document = prevDocument;
    }
  }
});
