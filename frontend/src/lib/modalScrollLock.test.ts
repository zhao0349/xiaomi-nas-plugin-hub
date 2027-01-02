import assert from 'node:assert/strict';
import test from 'node:test';
import {
  computeScrollbarCompensation,
  createModalScrollLockManager,
  hasStableScrollbarGutter,
  resolveScrollLockTarget,
  type ScrollLockTargetLike,
} from './modalScrollLock.ts';

function createMockDom(options: {
  innerWidth: number;
  clientWidth: number;
  bodyPaddingRight?: string;
  htmlScrollbarGutter?: string;
  bodyScrollbarGutter?: string;
  liveDom?: boolean;
  lockedBodyClientWidth?: number;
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
  const bodyStyle = {
    overflow: '',
    paddingRight: options.bodyPaddingRight ?? '',
  };
  const body: ScrollLockTargetLike = {
    get clientWidth() {
      if (typeof options.lockedBodyClientWidth === 'number' && bodyStyle.overflow === 'hidden') {
        return options.lockedBodyClientWidth;
      }
      return options.clientWidth;
    },
    ...(options.liveDom ? { getBoundingClientRect: () => ({}) } : {}),
    style: bodyStyle,
    ownerDocument: null,
  };
  body.ownerDocument = {
    documentElement: docEl,
    body,
    defaultView: {
      innerWidth: options.innerWidth,
      getComputedStyle: (el: unknown) => {
        if (el === docEl) {
          return { paddingRight: '0px', scrollbarGutter: options.htmlScrollbarGutter ?? 'auto' };
        }
        return {
          paddingRight: body.style.paddingRight || '0px',
          scrollbarGutter: options.bodyScrollbarGutter ?? 'auto',
        };
      },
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

test('modalScrollLock skips duplicate padding when scrollbar-gutter: stable holds layout width', () => {
  assert.equal(hasStableScrollbarGutter('stable'), true);
  assert.equal(hasStableScrollbarGutter('stable both-edges'), true);
  assert.equal(hasStableScrollbarGutter('auto'), false);

  const mgr = createModalScrollLockManager();
  const { body, vars } = createMockDom({
    innerWidth: 1440,
    clientWidth: 1434,
    htmlScrollbarGutter: 'stable',
  });

  const relBody = mgr.acquire(body);
  assert.equal(body.style.overflow, 'hidden');
  assert.equal(body.style.paddingRight, '');
  assert.equal(vars.has('--hg-scrollbar-comp'), false);
  relBody();
  assert.equal(body.style.overflow, '');
  assert.equal(body.style.paddingRight, '');

  const stableContainer: ScrollLockTargetLike = {
    clientWidth: 985,
    offsetWidth: 1000,
    style: {
      overflow: '',
      overflowY: 'auto',
      paddingRight: '8px',
    },
    ownerDocument: {
      documentElement: null,
      body: null,
      defaultView: {
        innerWidth: 1440,
        getComputedStyle: () => ({ paddingRight: '8px', scrollbarGutter: 'stable both-edges' }),
      },
    },
  };

  const relContainer = mgr.acquire(stableContainer);
  assert.equal(stableContainer.style.overflowY, 'hidden');
  assert.equal(stableContainer.style.paddingRight, '8px');
  relContainer();
  assert.equal(stableContainer.style.overflowY, 'auto');
  assert.equal(stableContainer.style.paddingRight, '8px');
});

test('modalScrollLock measures live DOM clientWidth expansion accurately without false compensation', () => {
  const mgr = createModalScrollLockManager();

  // Live DOM whose clientWidth expands 1434 -> 1440 when overflow becomes hidden (no stable gutter)
  const expanding = createMockDom({
    innerWidth: 1440,
    clientWidth: 1434,
    bodyPaddingRight: '4px',
    liveDom: true,
    lockedBodyClientWidth: 1440,
  });
  const relExp = mgr.acquire(expanding.body);
  assert.equal(expanding.body.style.overflow, 'hidden');
  assert.equal(expanding.body.style.paddingRight, '10px');
  assert.equal(expanding.vars.get('--hg-scrollbar-comp'), '6px');
  relExp();
  assert.equal(expanding.body.style.overflow, '');
  assert.equal(expanding.body.style.paddingRight, '4px');
  assert.equal(expanding.vars.has('--hg-scrollbar-comp'), false);

  // Live DOM whose clientWidth stays 1434 -> 1434 when overflow becomes hidden (zero expansion -> zero compensation)
  const steady = createMockDom({
    innerWidth: 1440,
    clientWidth: 1434,
    liveDom: true,
    lockedBodyClientWidth: 1434,
  });
  const relSteady = mgr.acquire(steady.body);
  assert.equal(steady.body.style.overflow, 'hidden');
  assert.equal(steady.body.style.paddingRight, '');
  assert.equal(steady.vars.has('--hg-scrollbar-comp'), false);
  relSteady();
  assert.equal(steady.body.style.overflow, '');
});
