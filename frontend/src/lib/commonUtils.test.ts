import assert from 'node:assert/strict';
import test from 'node:test';
import { isPlainObject } from './commonUtils';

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
