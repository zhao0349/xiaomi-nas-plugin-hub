import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { HyperGlassCheckbox } from '../components/HyperGlassCheckbox.tsx';
import { HyperGlassNumberInput } from '../components/HyperGlassNumberInput.tsx';
import { HyperGlassRadio } from '../components/HyperGlassRadio.tsx';
import { HyperGlassTextarea } from '../components/HyperGlassTextarea.tsx';
import { MobilePickerSheet } from '../components/MobilePickerSheet.tsx';
import { TimePicker } from '../components/TimePicker.tsx';
import {
  WHEEL_ROW_HEIGHT,
  WheelColumn,
  WheelGroup,
  resolveWheelIndexFromScrollTop,
  resolveWheelRowDistance,
} from '../components/WheelPicker.tsx';
import {
  cancelMobilePickerDraft,
  computeDesktopPopoverLayout,
  prefersReducedMotion,
  confirmMobilePickerDraft,
  findEnabledPickerIndex,
  measureDesktopPopoverContainerCoords,
  openMobilePickerDraft,
  resolveDesktopPopoverFixedContainer,
  stepNumberInputValue,
  stepWheelIndex,
  updateMobilePickerDraft,
} from './pickerState.ts';
import { resolveTaskProgressPresentation } from './taskProgressState.ts';
import {
  formatTimeDisplay,
  isValidTimePart,
  normalizeTimeParts,
  resolveTimeWheelInitialParts,
  serializeTimeParts,
  splitTimeParts,
} from './timePickerState.ts';

test('picker keyboard lookup skips disabled rows and reports no selectable row', () => {
  const options = [{ disabled: true }, {}, { disabled: true }, {}, { disabled: true }];
  assert.equal(findEnabledPickerIndex(options, 0, 1), 1); // Home
  assert.equal(findEnabledPickerIndex(options, options.length - 1, -1), 3); // End
  assert.equal(findEnabledPickerIndex(options, 2, 1), 3);
  assert.equal(findEnabledPickerIndex(options, 2, -1), 1);
  assert.equal(findEnabledPickerIndex(options, 4, 1), -1);
  assert.equal(findEnabledPickerIndex(options, 0, -1), -1);
  assert.equal(findEnabledPickerIndex([{ disabled: true }], 0, 1), -1);
  assert.equal(findEnabledPickerIndex([], 0, 1), -1);
});

test('AdaptivePicker wheel step, mobile draft, and confirming ProgressBar presentation', () => {
  assert.equal(stepWheelIndex(5, 0, -1), 0);
  assert.equal(stepWheelIndex(5, 2, 1), 3);

  const draft = updateMobilePickerDraft(openMobilePickerDraft<string>('1h'), '24h');
  assert.equal(cancelMobilePickerDraft(draft).committedValue, '1h');
  assert.equal(confirmMobilePickerDraft(draft).committedValue, '24h');

  assert.equal(stepNumberInputValue('', 1, { min: 3, max: 90 }), '3');
  assert.equal(stepNumberInputValue('abc', -1, { max: 10 }), '0');
  assert.equal(stepNumberInputValue('90', 1, { min: 3, max: 90 }), '90');
  assert.equal(stepNumberInputValue('3', -1, { min: 3, max: 90 }), '3');
  assert.equal(stepNumberInputValue('120', -1, { min: 3, max: 90 }), '90');
  assert.equal(stepNumberInputValue('0.1', 1, { step: 0.2 }), '0.3');
  assert.equal(stepNumberInputValue('1.25', 1, { step: 1 }), '2.25');
  assert.equal(stepNumberInputValue(`1.${'0'.repeat(120)}`, 1, { step: 1 }), '2');
  assert.equal(stepNumberInputValue('1e-3', 1, { step: 0.1 }), '0.101');
  assert.equal(stepNumberInputValue('0', 1, { step: 1e-7 }), '1e-7');

  const numberInputRef = React.createRef<HTMLInputElement>();
  const numberWithUnitHtml = renderToStaticMarkup(
    React.createElement(HyperGlassNumberInput, { ref: numberInputRef, value: '30', onChange: () => {}, min: 10, max: 60, unit: '秒', stepperLabel: '时长' }),
  );
  assert.ok(numberWithUnitHtml.includes('aria-label="减少 时长"') && numberWithUnitHtml.includes('aria-label="增加 时长"'));
  assert.ok(!numberWithUnitHtml.includes('stepperLabel'));
  assert.ok(numberWithUnitHtml.includes('hg-number-field') && numberWithUnitHtml.includes('type="number"'));
  assert.ok(numberWithUnitHtml.includes('hg-number-unit') && numberWithUnitHtml.includes('>秒<'));
  assert.equal((numberWithUnitHtml.match(/class="hg-number-step"/g) ?? []).length, 2);

  const numberNoStepperHtml = renderToStaticMarkup(
    React.createElement(HyperGlassNumberInput, { ref: () => {}, value: '443', onChange: () => {}, stepper: false }),
  );
  assert.ok(!numberNoStepperHtml.includes('hg-number-stepper'));

  const textareaRef = React.createRef<HTMLTextAreaElement>();
  const textareaEl = HyperGlassTextarea({ ref: textareaRef, variant: 'code', value: 'pem', onChange: () => {} });
  assert.equal((textareaEl.props as { ref?: React.Ref<HTMLTextAreaElement> }).ref, textareaRef);
  const codeTextareaHtml = renderToStaticMarkup(
    React.createElement(HyperGlassTextarea, { ref: textareaRef, variant: 'code', value: 'pem', onChange: () => {} }),
  );
  assert.ok(codeTextareaHtml.includes('<textarea') && codeTextareaHtml.includes('hg-textarea is-code'));

  const iconOnlyCheckboxHtml = renderToStaticMarkup(
    React.createElement(HyperGlassCheckbox, { checked: true, ariaLabel: '选择', onChange: () => {} }),
  );
  assert.ok(iconOnlyCheckboxHtml.includes('type="checkbox"') && iconOnlyCheckboxHtml.includes('aria-label="选择"'));
  assert.ok(iconOnlyCheckboxHtml.includes('hg-check-box') && !iconOnlyCheckboxHtml.includes('hg-check-copy'));

  const radioHtml = renderToStaticMarkup(
    React.createElement(HyperGlassRadio, { name: 'mode', value: 'keep', checked: true, label: '保留配置', onChange: () => {} }),
  );
  assert.ok(radioHtml.includes('type="radio"') && radioHtml.includes('hg-radio-box') && radioHtml.includes('hg-radio-dot'));
  assert.ok(radioHtml.includes('hg-check-copy') && radioHtml.includes('保留配置'));

  assert.equal(resolveTaskProgressPresentation(95, false, 'transferring').tone, 'primary');
  const unconfirmed = resolveTaskProgressPresentation(100, false, 'completed');
  assert.equal(unconfirmed.tone, 'primary');
  assert.equal(unconfirmed.statusText, '已传输 100% · 正在确认');
  assert.equal(unconfirmed.isIndeterminateConfirm, true);
  assert.equal(resolveTaskProgressPresentation(100, true, 'completed').tone, 'success');
});

test('Shared WheelPicker, MobilePickerSheet, and TimePicker state + SSR', () => {
  assert.equal(WHEEL_ROW_HEIGHT, 40);
  assert.equal(resolveWheelIndexFromScrollTop(-12, 10), 0);
  assert.equal(resolveWheelIndexFromScrollTop(0, 10), 0);
  assert.equal(resolveWheelIndexFromScrollTop(19, 10), 0);
  assert.equal(resolveWheelIndexFromScrollTop(21, 10), 1);
  assert.equal(resolveWheelIndexFromScrollTop(9999, 10), 9);
  assert.equal(resolveWheelIndexFromScrollTop(80, 0), 0);
  assert.equal(resolveWheelRowDistance(3, 3), 0);
  assert.equal(resolveWheelRowDistance(2, 3), 1);
  assert.equal(resolveWheelRowDistance(6, 3), 2);

  assert.deepEqual(splitTimeParts('08:05', false), ['08', '05']);
  assert.deepEqual(splitTimeParts('08:05:09', true), ['08', '05', '09']);
  assert.equal(isValidTimePart('24', 0, { allowEndOfDay: true }), true);
  assert.equal(isValidTimePart('24', 0, { allowEndOfDay: false }), false);
  assert.equal(isValidTimePart('00', 1, { allowEndOfDay: true, hourText: '24' }), true);
  assert.equal(isValidTimePart('15', 1, { allowEndOfDay: true, hourText: '24' }), false);
  assert.deepEqual(normalizeTimeParts(['24', '45'], { allowEndOfDay: true }), ['24', '00']);
  assert.equal(serializeTimeParts(['9', '5'], { showSeconds: false }), '09:05');
  assert.equal(serializeTimeParts(['24', '0'], { allowEndOfDay: true }), '24:00');
  assert.equal(serializeTimeParts(['24', '01'], { allowEndOfDay: true }), '');
  assert.deepEqual(resolveTimeWheelInitialParts(['99', ''], { allowEndOfDay: true }), ['00', '00']);
  assert.equal(formatTimeDisplay(['9', ''], false), '09:--');

  const wheelHtml = renderToStaticMarkup(
    React.createElement(WheelGroup, {
      unitLabels: ['小时', '分钟'],
      testId: 'test-wheel',
      children: React.createElement(WheelColumn, {
        options: [
          { value: '00', label: '00' },
          { value: '01', label: '01' },
        ],
        value: '01',
        onChange: () => {},
        ariaLabel: '小时',
        tabularNums: true,
        itemTestIdPrefix: 'hour-',
      }),
    }),
  );
  assert.ok(wheelHtml.includes('hg-wheel-viewport has-units'));
  assert.ok(wheelHtml.includes('hg-wheel-stage') && wheelHtml.includes('hg-wheel-lens'));
  assert.ok(wheelHtml.includes('hg-wheel-column hg-tabular-nums'));
  assert.ok(wheelHtml.includes('data-testid="hour-01"') && wheelHtml.includes('hg-wheel-row-label'));

  const closedSheetHtml = renderToStaticMarkup(
    React.createElement(MobilePickerSheet, {
      isOpen: false,
      title: '测试选择',
      portalOriginRef: { current: null },
      onCancel: () => {},
      onConfirm: () => {},
      children: null,
    }),
  );
  assert.equal(closedSheetHtml, '');

  const openSheetHtml = renderToStaticMarkup(
    React.createElement(MobilePickerSheet, {
      isOpen: true,
      title: '测试选择',
      portalOriginRef: { current: null },
      testId: 'demo-sheet',
      onCancel: () => {},
      onConfirm: () => {},
      children: React.createElement('div', null, 'body'),
    }),
  );
  assert.ok(openSheetHtml.includes('hg-picker-sheet-backdrop'));
  assert.ok(openSheetHtml.includes('hg-picker-sheet-topbar'));
  assert.ok(openSheetHtml.includes('>取消<') && openSheetHtml.includes('>确定<'));
  assert.ok(!openSheetHtml.includes('hg-btn'));

  const timePickerHtml = renderToStaticMarkup(
    React.createElement(TimePicker, {
      label: '结束时间',
      value: '24:00',
      allowEndOfDay: true,
      testId: 'rule-end',
      onChange: () => {},
    }),
  );
  assert.ok(timePickerHtml.includes('data-testid="rule-end"'));
  assert.ok(timePickerHtml.includes('value="24"') && timePickerHtml.includes('value="00"'));
});

test('computeDesktopPopoverLayout clamps edges, flips upward, handles modal backdrop scale, and flags offscreen triggers', () => {
  // 1. Standard downward placement inside viewport
  const downward = computeDesktopPopoverLayout(
    { left: 100, top: 120, right: 280, bottom: 160, width: 180, height: 40 },
    { left: 0, top: 0, right: 1280, bottom: 800 },
    { left: 0, top: 0, right: 1280, bottom: 800 },
  );
  assert.equal(downward.offscreen, false);
  assert.equal(downward.flipUpward, false);
  assert.equal(downward.left, 100);
  assert.equal(downward.width, 240);
  assert.equal(downward.top, 166);
  assert.equal(downward.bottom, null);
  assert.equal(downward.maxHeight, 290);

  // 2. Right-aligned narrow trigger aligns to trigger right edge without exceeding bounds
  const endAligned = computeDesktopPopoverLayout(
    { left: 1120, top: 100, right: 1220, bottom: 138, width: 100, height: 38 },
    { left: 0, top: 0, right: 1280, bottom: 800 },
    { left: 0, top: 0, right: 1280, bottom: 800 },
  );
  assert.equal(endAligned.left, 980);
  assert.equal(endAligned.width, 240);

  // 3. Near bottom of modal/viewport -> flips upward anchored relative to backdrop container
  const modalFlipped = computeDesktopPopoverLayout(
    { left: 400, top: 680, right: 660, bottom: 720, width: 260, height: 40 },
    { left: 320, top: 180, right: 960, bottom: 740 },
    { left: 0, top: 0, right: 1280, bottom: 800 },
    {
      container: { left: 20, top: 20, right: 1260, bottom: 780, scaleX: 1, scaleY: 1 },
    },
  );
  assert.equal(modalFlipped.offscreen, false);
  assert.equal(modalFlipped.flipUpward, true);
  assert.equal(modalFlipped.left, 380);
  assert.equal(modalFlipped.width, 260);
  assert.equal(modalFlipped.top, null);
  assert.equal(modalFlipped.bottom, 106);
  assert.equal(modalFlipped.maxHeight, 290);

  // 4. Scrolled completely above modal body clip bounds -> offscreen auto-close
  const scrolledOut = computeDesktopPopoverLayout(
    { left: 400, top: 110, right: 660, bottom: 150, width: 260, height: 40 },
    { left: 320, top: 180, right: 960, bottom: 740 },
    { left: 0, top: 0, right: 1280, bottom: 800 },
  );
  assert.equal(scrolledOut.offscreen, true);

  // 5. Fixed container resolution & padding-box coordinate measurement for desktop_micro_app
  const fakeBackdrop = { getAttribute: () => null };
  const fakeDesktopShell = { getAttribute: (name: string) => (name === 'data-host-channel' ? 'desktop_micro_app' : null) };
  const fakeLanShell = { getAttribute: (name: string) => (name === 'data-host-channel' ? 'lan_browser' : null) };
  assert.equal(resolveDesktopPopoverFixedContainer(fakeBackdrop, fakeDesktopShell), fakeBackdrop);
  assert.equal(resolveDesktopPopoverFixedContainer(null, fakeDesktopShell), fakeDesktopShell);
  assert.equal(resolveDesktopPopoverFixedContainer(null, fakeLanShell), null);
  assert.equal(resolveDesktopPopoverFixedContainer(null, {} as DocumentFragment), null);

  const measured = measureDesktopPopoverContainerCoords({
    getBoundingClientRect: () => ({ left: 100, top: 50, right: 500, bottom: 350, width: 400, height: 300 }),
    offsetWidth: 200,
    offsetHeight: 150,
    clientLeft: 2,
    clientTop: 3,
    clientWidth: 196,
    clientHeight: 144,
  });
  assert.deepEqual(measured, {
    left: 104,
    top: 56,
    right: 496,
    bottom: 344,
    scaleX: 2,
    scaleY: 2,
  });
});

test('prefersReducedMotion handles SSR, missing matchMedia, matches, and thrown errors', () => {
  const originalWindow = globalThis.window;
  try {
    Object.defineProperty(globalThis, 'window', {
      value: undefined,
      configurable: true,
      writable: true,
    });
    assert.equal(prefersReducedMotion(), false);

    Object.defineProperty(globalThis, 'window', {
      value: {},
      configurable: true,
      writable: true,
    });
    assert.equal(prefersReducedMotion(), false);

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

    Object.defineProperty(globalThis, 'window', {
      value: {
        matchMedia: () => ({ matches: false }),
      },
      configurable: true,
      writable: true,
    });
    assert.equal(prefersReducedMotion(), false);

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
