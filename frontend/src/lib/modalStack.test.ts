import test from 'node:test';
import assert from 'node:assert/strict';
import {
  createModalStackState,
  pushModal,
  popTopModal,
  closeModalById,
  getTopModal,
  cycleFocusIndex,
} from './modalStack';
import {
  resolvePoppedTriggerId,
  focusElementWithoutScroll,
} from '../components/ModalStack';

test('ModalStack pushes nested modals and pops only the topmost layer on Escape/backdrop', () => {
  let state = createModalStackState<{ pkgId: string }>();
  assert.equal(getTopModal(state), null);

  state = pushModal(state, {
    id: 'parent-form',
    title: '新建备份任务',
    triggerElementId: 'btn-new-task',
    payload: { pkgId: 'webdav' },
  });
  state = pushModal(state, {
    id: 'child-dir-picker',
    title: '选择 NAS 目录',
    triggerElementId: 'btn-pick-dir',
    payload: { pkgId: 'webdav' },
  });

  assert.equal(state.stack.length, 2);
  assert.equal(getTopModal(state)?.id, 'child-dir-picker');

  // First Escape pops only child-dir-picker and records its triggerElementId
  state = popTopModal(state);
  assert.equal(state.stack.length, 1);
  assert.equal(getTopModal(state)?.id, 'parent-form');
  assert.equal(state.lastRestoredTriggerId, 'btn-pick-dir');

  // Second Escape pops parent-form and restores focus to btn-new-task
  state = popTopModal(state);
  assert.equal(state.stack.length, 0);
  assert.equal(getTopModal(state), null);
  assert.equal(state.lastRestoredTriggerId, 'btn-new-task');
});

test('closeModalById removes targeted modal and records triggerElementId', () => {
  let state = createModalStackState();
  state = pushModal(state, {
    id: 'uninstall-dockerctl',
    title: '卸载 Docker 控制台？',
    triggerElementId: 'uninstall-btn-dockerctl',
  });
  state = closeModalById(state, 'uninstall-dockerctl');
  assert.equal(state.stack.length, 0);
  assert.equal(state.lastRestoredTriggerId, 'uninstall-btn-dockerctl');
});

test('cycleFocusIndex wraps forward and backward within focusable controls', () => {
  assert.equal(cycleFocusIndex(0, 3, false), 1);
  assert.equal(cycleFocusIndex(2, 3, false), 0);
  assert.equal(cycleFocusIndex(0, 3, true), 2);
  assert.equal(cycleFocusIndex(2, 3, true), 1);
  assert.equal(cycleFocusIndex(0, 0, false), -1);
});

test('resolvePoppedTriggerId respects explicit override and falls back to popped entry trigger', () => {
  const outer = { id: 'upload', title: '自定义安装', triggerElementId: 'hubMoreMenuBtn' };
  const inner = { id: 'developer-mode', title: '开启开发者模式', triggerElementId: 'install-developer-mode-switch' };

  assert.equal(resolvePoppedTriggerId([outer, inner], [outer], 'install-developer-mode-banner'), 'install-developer-mode-banner');
  assert.equal(resolvePoppedTriggerId([outer, inner], [outer], null), 'install-developer-mode-switch');
  assert.equal(resolvePoppedTriggerId([outer], [], null), 'hubMoreMenuBtn');
  assert.equal(resolvePoppedTriggerId([outer], [outer, inner], 'ignored'), null);
});

test('focusElementWithoutScroll always passes preventScroll and never falls back to parameterless focus', () => {
  const calls: Array<FocusOptions | undefined> = [];
  const ok = focusElementWithoutScroll({
    focus(opts?: FocusOptions) {
      calls.push(opts);
    },
  });
  assert.equal(ok, true);
  assert.deepEqual(calls, [{ preventScroll: true }]);

  const legacyCalls: Array<FocusOptions | undefined> = [];
  const legacyOk = focusElementWithoutScroll({
    focus(opts?: FocusOptions) {
      legacyCalls.push(opts);
      if (opts !== undefined) {
        throw new TypeError('options not supported');
      }
    },
  });
  assert.equal(legacyOk, false);
  assert.deepEqual(legacyCalls, [{ preventScroll: true }]);
  assert.equal(focusElementWithoutScroll(null), false);
});
