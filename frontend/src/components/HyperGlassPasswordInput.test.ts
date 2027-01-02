import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { HyperGlassPasswordInput } from './HyperGlassPasswordInput.tsx';

test('HyperGlassPasswordInput defaults to password type with accessible toggle button and forwards attributes', () => {
  const html = renderToStaticMarkup(
    React.createElement(HyperGlassPasswordInput, {
      id: 'lan-password',
      name: 'password',
      className: 'hg-text-input',
      autoComplete: 'current-password',
      placeholder: '输入密码',
      'data-testid': 'pw-input',
      toggleTestId: 'pw-toggle',
    }),
  );

  assert.match(html, /type="password"/);
  assert.match(html, /id="lan-password"/);
  assert.match(html, /name="password"/);
  assert.match(html, /class="hg-text-input hg-password-input"/);
  assert.match(html, /data-testid="pw-input"/);
  assert.match(html, /type="button"/);
  assert.match(html, /class="hg-password-toggle"/);
  assert.match(html, /aria-label="显示密码"/);
  assert.match(html, /aria-pressed="false"/);
  assert.match(html, /data-testid="pw-toggle"/);
});

test('HyperGlassPasswordInput honors custom reveal labels and disabled state', () => {
  const html = renderToStaticMarkup(
    React.createElement(HyperGlassPasswordInput, {
      id: 'token-field',
      disabled: true,
      revealLabel: '显示令牌',
      hideLabel: '隐藏令牌',
    }),
  );

  assert.match(html, /class="hg-password-field is-disabled"/);
  assert.match(html, /aria-label="显示令牌"/);
  const disabledMatches = html.match(/\bdisabled=""/g) ?? [];
  assert.equal(disabledMatches.length, 2);
});
