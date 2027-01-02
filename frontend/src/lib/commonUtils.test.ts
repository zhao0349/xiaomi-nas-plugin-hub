import assert from 'node:assert/strict';
import test from 'node:test';
import { isPlainObject, prefersReducedMotion } from './commonUtils';

test('isPlainObject distinguishes plain objects from arrays, null, and primitives', () => {
  assert.equal(isPlainObject({}), true);
  assert.equal(isPlainObject({ a: 1 }), true);
  assert.equal(isPlainObject(Object.create(null)), true);
  assert.equal(isPlainObject(null), false);
  assert.equal(isPlainObject(undefined), false);
  assert.equal(isPlainObject([]), false);
  assert.equal(isPlainObject('str'), false);
  assert.equal(isPlainObject(42), false);
  assert.equal(isPlainObject(true), false);
});

test('prefersReducedMotion handles SSR, missing matchMedia, matches, and thrown errors', () => {
  const originalWindow = globalThis.window;
  try {
    // SSR / undefined window
    Object.defineProperty(globalThis, 'window', {
      value: undefined,
      configurable: true,
      writable: true,
    });
    assert.equal(prefersReducedMotion(), false);

    // Missing matchMedia
    Object.defineProperty(globalThis, 'window', {
      value: {},
      configurable: true,
      writable: true,
    });
    assert.equal(prefersReducedMotion(), false);

    // Matches true
    let lastQuery = '';
    Object.defineProperty(globalThis, 'window', {
      value: {
        matchMedia: (query: string) => {
          lastQuery = query;
          return { matches: true };
        },
      },
      configurable: true,
      writable: true,
    });
    assert.equal(prefersReducedMotion(), true);
    assert.equal(lastQuery, '(prefers-reduced-motion: reduce)');

    // Matches false
    Object.defineProperty(globalThis, 'window', {
      value: {
        matchMedia: () => ({ matches: false }),
      },
      configurable: true,
      writable: true,
    });
    assert.equal(prefersReducedMotion(), false);

    // Throws inside matchMedia
    Object.defineProperty(globalThis, 'window', {
      value: {
        matchMedia: () => {
          throw new Error('unsupported');
        },
      },
      configurable: true,
      writable: true,
    });
    assert.equal(prefersReducedMotion(), false);
  } finally {
    Object.defineProperty(globalThis, 'window', {
      value: originalWindow,
      configurable: true,
      writable: true,
    });
  }
});
