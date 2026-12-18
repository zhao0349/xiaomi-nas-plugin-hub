import assert from 'node:assert/strict';
import test from 'node:test';
import {
  computeScrollbarCompensation,
  createModalScrollLockManager,
  resolveScrollLockTarget,
  type ScrollLockTargetLike,
} from './modalScrollLock.ts';

function createMockDom(options: {
  innerWidth: number;
  clientWidth: number;
  bodyPaddingRight?: string;
}) {
  const vars = new Map<string, string>();
  const docEl = {
    clientWidth: options.clientWidth,
    style: {
      setProperty: (k: string, v: string) => {
        vars.set(k, v);
      },
      removeProperty: (k: string) => {
        vars.delete(k);
      },
      getPropertyValue: (k: string) => vars.get(k) ?? '',
    },
  };
  const body: ScrollLockTargetLike = {
    clientWidth: options.clientWidth,
    style: {
      overflow: '',
      paddingRight: options.bodyPaddingRight ?? '',
    },
    ownerDocument: null,
  };
  body.ownerDocument = {
    documentElement: docEl,
    body,
    defaultView: {
      innerWidth: options.innerWidth,
      getComputedStyle: () => ({ paddingRight: body.style.paddingRight || '0px' }),
    },
  };
  return { body, vars };
}

test('computeScrollbarCompensation measures exact scrollbar gutter and preserves existing padding', () => {
  assert.deepEqual(computeScrollbarCompensation(1280, 1265, 0), {
    scrollbarWidth: 15,
    nextPaddingRightPx: 15,
  });
  assert.deepEqual(computeScrollbarCompensation(1280, 1265, 10), {
    scrollbarWidth: 15,
    nextPaddingRightPx: 25,
  });
  assert.deepEqual(computeScrollbarCompensation(390, 390, 0), {
    scrollbarWidth: 0,
    nextPaddingRightPx: 0,
  });
});

test('modalScrollLock ref-counts nested modals, compensates body width, and releases idempotently', () => {
  const mgr = createModalScrollLockManager();
  const { body, vars } = createMockDom({ innerWidth: 1280, clientWidth: 1265 });

  const rel1 = mgr.acquire(body);
  assert.equal(body.style.overflow, 'hidden');
  assert.equal(body.style.paddingRight, '15px');
  assert.equal(vars.get('--hg-scrollbar-comp'), '15px');

  // Nested second modal must not double-add padding or lose initial values
  const rel2 = mgr.acquire(body);
  assert.equal(body.style.paddingRight, '15px');

  // Calling rel2 twice must not release early
  rel2();
  rel2();
  assert.equal(body.style.overflow, 'hidden');
  assert.equal(body.style.paddingRight, '15px');

  // Releasing outer lock restores original state cleanly
  rel1();
  assert.equal(body.style.overflow, '');
  assert.equal(body.style.paddingRight, '');
  assert.equal(vars.has('--hg-scrollbar-comp'), false);
});

test('modalScrollLock compensates bounded desktop micro-app scroll containers independently', () => {
  const mgr = createModalScrollLockManager();
  const innerContainer: ScrollLockTargetLike = {
    clientWidth: 985,
    offsetWidth: 1000,
    style: {
      overflow: '',
      overflowY: 'auto',
      paddingRight: '8px',
    },
    ownerDocument: null,
  };

  const rel = mgr.acquire(innerContainer);
  assert.equal(innerContainer.style.overflowY, 'hidden');
  assert.equal(innerContainer.style.paddingRight, '23px');

  rel();
  assert.equal(innerContainer.style.overflowY, 'auto');
  assert.equal(innerContainer.style.paddingRight, '8px');
});

test('resolveScrollLockTarget locates desktop scrollport for both nested contents and sibling overlays', () => {
  const scrollport = { nodeName: 'DIV' } as unknown as HTMLElement;
  const appShell = {
    querySelector: (selector: string) =>
      selector === '[data-hg-scroll-container="true"]' ? scrollport : null,
  } as unknown as HTMLElement;

  const insideContent = {
    closest: (selector: string) =>
      selector === '[data-hg-scroll-container="true"]' ? scrollport : null,
  } as unknown as HTMLElement;
  assert.equal(resolveScrollLockTarget(insideContent), scrollport);

  const siblingOverlay = {
    closest: (selector: string) =>
      selector === '.hg-app-shell' ? appShell : null,
  } as unknown as HTMLElement;
  assert.equal(resolveScrollLockTarget(siblingOverlay), scrollport);

  const outsideDesktop = {
    closest: () => null,
  } as unknown as HTMLElement;
  assert.equal(resolveScrollLockTarget(outsideDesktop), null);
});
