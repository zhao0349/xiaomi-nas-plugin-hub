import assert from 'node:assert/strict';
import test from 'node:test';
import { useEffect, useLayoutEffect } from 'react';

test('useIsomorphicLayoutEffect resolves to useEffect in SSR and useLayoutEffect in browser', async () => {
  const originalWindow = globalThis.window;
  try {
    Object.defineProperty(globalThis, 'window', {
      value: undefined,
      configurable: true,
      writable: true,
    });
    const ssrMod = await import(`./useIsomorphicLayoutEffect.ts?ssr=${Date.now()}`);
    assert.equal(ssrMod.useIsomorphicLayoutEffect, useEffect);

    Object.defineProperty(globalThis, 'window', {
      value: {},
      configurable: true,
      writable: true,
    });
    const browserMod = await import(`./useIsomorphicLayoutEffect.ts?browser=${Date.now()}`);
    assert.equal(browserMod.useIsomorphicLayoutEffect, useLayoutEffect);
  } finally {
    Object.defineProperty(globalThis, 'window', {
      value: originalWindow,
      configurable: true,
      writable: true,
    });
  }
});
