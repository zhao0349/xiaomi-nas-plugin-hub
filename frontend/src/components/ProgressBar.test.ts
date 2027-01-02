import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { ProgressBar } from './ProgressBar';
import { deriveProgressBarModel } from '../lib/deviceManagerState';

describe('ProgressBar', () => {
  it('emits ups-countdown track, tone, and text classes for synthetic UPS countdown models', () => {
    const model = deriveProgressBarModel({
      kind: 'ups-countdown',
      elapsedSec: 45,
      shutdownAfterSec: 90,
      remainingSec: 45,
    });

    assert.equal(model.kind, 'ups-countdown');
    assert.equal(model.tone, 'danger-countdown');

    const html = renderToStaticMarkup(
      React.createElement(ProgressBar, {
        model,
        ariaLabel: 'UPS 断电自动关机倒计时',
        showHeader: true,
      }),
    );

    assert.match(html, /class="hg-progress-track hg-progress-track-ups-countdown"/);
    assert.match(html, /class="hg-progress-fill hg-progress-tone-danger-countdown"/);
    assert.match(html, /class="hg-progress-value tabular-nums hg-progress-text-danger-countdown"/);
    assert.match(html, /class="hg-progress-status hg-progress-text-danger-countdown"/);
  });
});
