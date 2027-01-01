import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildFieldAriaProps,
  clearFieldErrorState,
  createFormValidationState,
  focusFirstInvalidField,
  resolveActiveFormError,
  resolveFieldAriaProps,
  resolveVisibleFieldError,
  setFieldErrorState,
  setValidationErrorsState,
  submitFormState,
  touchFieldState,
} from './useFormValidation';

test('untouched empty fields report no visible error until blur or submit', () => {
  type Field = 'name' | 'port';
  let state = createFormValidationState<Field>();

  assert.equal(resolveVisibleFieldError(state, 'name', '请输入应用名称'), null);
  assert.equal(resolveVisibleFieldError(state, 'port', '请输入端口'), null);

  state = touchFieldState(state, 'name');
  assert.equal(resolveVisibleFieldError(state, 'name', '请输入应用名称'), '请输入应用名称');
  assert.equal(resolveVisibleFieldError(state, 'port', '请输入端口'), null);

  state = submitFormState(state);
  assert.equal(resolveVisibleFieldError(state, 'port', '请输入端口'), '请输入端口');
});

test('editing a field clears its stale fieldError and formError immediately', () => {
  type Field = 'name' | 'url';
  let state = createFormValidationState<Field>();

  state = setValidationErrorsState(
    state,
    { name: '请输入摄像机名称', url: '请输入主码流地址' },
    '请输入摄像机名称',
  );
  assert.equal(state.formError, '请输入摄像机名称');
  assert.equal(resolveVisibleFieldError(state, 'name'), '请输入摄像机名称');

  state = clearFieldErrorState(state, 'name');
  assert.equal(state.formError, null);
  assert.equal(resolveVisibleFieldError(state, 'name'), null);
  assert.equal(resolveVisibleFieldError(state, 'url'), '请输入主码流地址');

  state = setFieldErrorState(state, 'name', '名称重复', { formError: '名称重复' });
  assert.equal(state.formError, '名称重复');
  state = clearFieldErrorState(state, 'name', false);
  assert.equal(state.fieldErrors.name, undefined);
  assert.equal(state.formError, '名称重复');
});

test('resolveActiveFormError preserves unresolved field errors across unrelated edits and clears when fixed', () => {
  type Field = 'name' | 'cloudPath';
  let state = createFormValidationState<Field>();

  state = setValidationErrorsState(state, { name: '请填写同步任务名称。' }, null, true);
  assert.equal(resolveActiveFormError(state), '请填写同步任务名称。');

  // Editing an unrelated field must not clear the unresolved name error.
  state = clearFieldErrorState(state, 'cloudPath');
  assert.equal(resolveVisibleFieldError(state, 'name'), '请填写同步任务名称。');
  assert.equal(resolveActiveFormError(state), '请填写同步任务名称。');

  // Fixing the invalid field clears both its field error and the derived active error.
  state = clearFieldErrorState(state, 'name');
  assert.equal(resolveVisibleFieldError(state, 'name'), null);
  assert.equal(resolveActiveFormError(state), null);

  // Form-level backend errors are derived when no field error exists and clear on edit.
  state = setValidationErrorsState(state, {}, '服务端保存失败', true);
  assert.equal(resolveActiveFormError(state), '服务端保存失败');
  state = clearFieldErrorState(state, 'cloudPath');
  assert.equal(resolveActiveFormError(state), null);
});

test('buildFieldAriaProps binds aria-invalid and aria-describedby only when invalid', () => {
  const validProps = buildFieldAriaProps({
    invalid: false,
    errorId: 'err-id',
    hintIds: ['hint-id'],
  });
  assert.equal(validProps['aria-invalid'], undefined);
  assert.equal(validProps['aria-describedby'], 'hint-id');

  const validNoHint = buildFieldAriaProps({
    invalid: false,
    errorId: 'err-id',
  });
  assert.equal(validNoHint['aria-invalid'], undefined);
  assert.equal(validNoHint['aria-describedby'], undefined);

  const invalidProps = buildFieldAriaProps({
    invalid: true,
    errorId: 'err-id',
    hintIds: ['hint-id', false, undefined, 'hint-id'],
  });
  assert.equal(invalidProps['aria-invalid'], true);
  assert.equal(invalidProps['aria-describedby'], 'hint-id err-id');
});

test('resolveFieldAriaProps keeps aria-invalid on all invalid fields but only links errorId when error matches visible banner', () => {
  type Field = 'retentionDays' | 'maxArchiveGb';
  const retentionErr = '保留天数需为 1 至 3650 之间的整数';
  const maxGbErr = '录像库空间上限需为 0 至 100000 之间的整数 GiB（0 表示不限制）';

  let state = createFormValidationState<Field>();
  state = setValidationErrorsState(state, { retentionDays: retentionErr }, null, true);

  // Both retentionDays=0 and maxArchiveGb=100001 are invalid, while banner shows retentionErr.
  const retentionAria = resolveFieldAriaProps(state, 'retentionDays', {
    errorId: 'nvr-storage-err',
    externalError: retentionErr,
    displayedError: retentionErr,
  });
  const maxGbAria = resolveFieldAriaProps(state, 'maxArchiveGb', {
    errorId: 'nvr-storage-err',
    externalError: maxGbErr,
    displayedError: retentionErr,
    hintIds: ['quota-hint'],
  });
  assert.deepEqual(retentionAria, {
    'aria-invalid': true,
    'aria-describedby': 'nvr-storage-err',
  });
  assert.deepEqual(maxGbAria, {
    'aria-invalid': true,
    'aria-describedby': 'quota-hint',
  });

  // Once retentionDays is fixed, banner advances to maxGbErr and aria-describedby follows.
  state = clearFieldErrorState(state, 'retentionDays');
  const fixedRetentionAria = resolveFieldAriaProps(state, 'retentionDays', {
    errorId: 'nvr-storage-err',
    externalError: null,
    displayedError: maxGbErr,
  });
  const activeMaxGbAria = resolveFieldAriaProps(state, 'maxArchiveGb', {
    errorId: 'nvr-storage-err',
    externalError: maxGbErr,
    displayedError: maxGbErr,
  });
  assert.deepEqual(fixedRetentionAria, {
    'aria-invalid': undefined,
    'aria-describedby': undefined,
  });
  assert.deepEqual(activeMaxGbAria, {
    'aria-invalid': true,
    'aria-describedby': 'nvr-storage-err',
  });

  // Multi-field fieldErrors without explicit displayedError only link the active banner field.
  const multiState = setValidationErrorsState(
    createFormValidationState<Field>(),
    { retentionDays: retentionErr, maxArchiveGb: maxGbErr },
    null,
    true,
  );
  assert.deepEqual(resolveFieldAriaProps(multiState, 'retentionDays', { errorId: 'banner-err' }), {
    'aria-invalid': true,
    'aria-describedby': 'banner-err',
  });
  assert.deepEqual(resolveFieldAriaProps(multiState, 'maxArchiveGb', { errorId: 'banner-err' }), {
    'aria-invalid': true,
    'aria-describedby': undefined,
  });
});

test('focusFirstInvalidField skips disabled/hidden elements and focuses first visible invalid control', () => {
  const focusedIds: string[] = [];
  const makeMockEl = (opts: {
    id: string;
    disabled?: boolean;
    hidden?: boolean;
    isConnected?: boolean;
  }) => {
    const el = {
      id: opts.id,
      isConnected: opts.isConnected ?? true,
      disabled: opts.disabled ?? false,
      hidden: opts.hidden ?? false,
      style: {},
      parentElement: null,
      hasAttribute: (name: string) => (name === 'hidden' ? Boolean(opts.hidden) : false),
      matches: (sel: string) => (sel === ':disabled' ? Boolean(opts.disabled) : false),
      closest: () => null,
      focus: () => {
        focusedIds.push(opts.id);
      },
      scrollIntoView: () => {},
    };
    return el as unknown as HTMLElement;
  };

  const disabledInvalid = makeMockEl({ id: 'disabled-field', disabled: true });
  const hiddenInvalid = makeMockEl({ id: 'hidden-field', hidden: true });
  const firstVisible = makeMockEl({ id: 'first-visible-invalid' });
  const secondVisible = makeMockEl({ id: 'second-visible-invalid' });

  const container = {
    querySelectorAll: () => [disabledInvalid, hiddenInvalid, firstVisible, secondVisible],
  } as unknown as ParentNode;

  const focused = focusFirstInvalidField(container);
  assert.equal(focused, firstVisible);
  assert.deepEqual(focusedIds, ['first-visible-invalid']);
  assert.equal(focusFirstInvalidField(null), null);
});
