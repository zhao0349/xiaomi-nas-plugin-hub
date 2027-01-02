import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { AnimatedPopover } from './AnimatedPopover.tsx';

test('AnimatedPopover renders nothing when closed and exposes semantic attributes when open', () => {
  const closedHtml = renderToStaticMarkup(
    React.createElement(
      AnimatedPopover,
      {
        isOpen: false,
        id: 'hub-menu',
        className: 'hg-topbar-menu-popover',
        role: 'menu',
        ariaLabel: '更多操作',
        testId: 'hg-hub-more-menu',
      },
      React.createElement('button', { type: 'button', role: 'menuitem' }, '关于'),
    ),
  );
  assert.equal(closedHtml, '');

  const openHtml = renderToStaticMarkup(
    React.createElement(
      AnimatedPopover,
      {
        isOpen: true,
        id: 'hub-menu',
        className: 'hg-topbar-menu-popover',
        role: 'menu',
        ariaLabel: '更多操作',
        testId: 'hg-hub-more-menu',
      },
      React.createElement('button', { type: 'button', role: 'menuitem' }, '关于'),
    ),
  );
  assert.match(openHtml, /id="hub-menu"/);
  assert.match(openHtml, /class="hg-topbar-menu-popover"/);
  assert.match(openHtml, /role="menu"/);
  assert.match(openHtml, /aria-label="更多操作"/);
  assert.match(openHtml, /data-testid="hg-hub-more-menu"/);
  assert.ok(!openHtml.includes('is-closing'));
});
