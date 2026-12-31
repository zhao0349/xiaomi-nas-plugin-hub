import assert from 'node:assert/strict';
import { test } from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  ReorderList,
  formatReorderAnnouncement,
  resolveReorderFocusTarget,
} from './ReorderList';

const sampleTracks = [
  { id: 1, title: '第一首' },
  { id: 2, title: '第二首' },
  { id: 3, title: '第三首' },
];

test('resolveReorderFocusTarget keeps focus on clicked button in middle rows and falls back at boundaries', () => {
  // First-row transition: moving up to index 0 disables "up", so focus shifts to "down".
  assert.equal(resolveReorderFocusTarget('up', 0, 3), 'down');
  assert.equal(resolveReorderFocusTarget('up', 0, 2), 'down');

  // Last-row transition: moving down to last index disables "down", so focus shifts to "up".
  assert.equal(resolveReorderFocusTarget('down', 2, 3), 'up');
  assert.equal(resolveReorderFocusTarget('down', 1, 2), 'up');

  // Middle-row transitions keep focus on the same directional button.
  assert.equal(resolveReorderFocusTarget('up', 1, 3), 'up');
  assert.equal(resolveReorderFocusTarget('down', 1, 3), 'down');
  assert.equal(resolveReorderFocusTarget('down', 0, 3), 'down');
  assert.equal(resolveReorderFocusTarget('up', 2, 3), 'up');

  // Drag/keyboard grip always stays on grip.
  assert.equal(resolveReorderFocusTarget('grip', 0, 3), 'grip');
  assert.equal(resolveReorderFocusTarget('grip', 1, 3), 'grip');
  assert.equal(resolveReorderFocusTarget('grip', 2, 3), 'grip');

  // Single-item list and invalid indices fall back to grip.
  assert.equal(resolveReorderFocusTarget('up', 0, 1), 'grip');
  assert.equal(resolveReorderFocusTarget('down', 0, 1), 'grip');
  assert.equal(resolveReorderFocusTarget('up', -1, 3), 'grip');
  assert.equal(resolveReorderFocusTarget('down', 3, 3), 'grip');
});

test('formatReorderAnnouncement formats 1-based position messages and guards invalid bounds', () => {
  assert.equal(formatReorderAnnouncement('第一首', 0, 3), '已将《第一首》移至第 1 位，共 3 首');
  assert.equal(formatReorderAnnouncement('第二首', 1, 3), '已将《第二首》移至第 2 位，共 3 首');
  assert.equal(formatReorderAnnouncement('第三首', 2, 3), '已将《第三首》移至第 3 位，共 3 首');
  assert.equal(formatReorderAnnouncement('唯一曲目', 0, 1), '已将《唯一曲目》移至第 1 位，共 1 首');
  assert.equal(formatReorderAnnouncement('越界', -1, 3), '');
  assert.equal(formatReorderAnnouncement('越界', 3, 3), '');
  assert.equal(formatReorderAnnouncement('空列表', 0, 0), '');
});

test('ReorderList renders single-pointer move buttons, boundary disabled states, and sibling live region', () => {
  const html = renderToStaticMarkup(
    React.createElement(ReorderList, {
      items: sampleTracks,
      editing: true,
      disabled: false,
      onMove: () => {},
      render: (item) => React.createElement('span', null, item.title),
    }),
  );

  // Live region must be a sibling outside <ul class="sl-tracks sl-sortable"> so ul.children only has <li> rows.
  assert.match(
    html,
    /<\/ul><p class="hg-sr-only" role="status" aria-live="polite" aria-atomic="true"><\/p>$/,
  );

  // First row: move-up disabled, move-down enabled.
  assert.match(html, /<button type="button" class="sl-move-btn" data-reorder-control="up" disabled="" aria-label="上移《第一首》"/);
  assert.match(html, /<button type="button" class="sl-move-btn" data-reorder-control="down" aria-label="下移《第一首》"/);

  // Middle row: both move-up and move-down enabled.
  assert.match(html, /<button type="button" class="sl-move-btn" data-reorder-control="up" aria-label="上移《第二首》"/);
  assert.match(html, /<button type="button" class="sl-move-btn" data-reorder-control="down" aria-label="下移《第二首》"/);

  // Last row: move-up enabled, move-down disabled.
  assert.match(html, /<button type="button" class="sl-move-btn" data-reorder-control="up" aria-label="上移《第三首》"/);
  assert.match(html, /<button type="button" class="sl-move-btn" data-reorder-control="down" disabled="" aria-label="下移《第三首》"/);
});

test('ReorderList disables all reorder controls for a single-item list and hides them when not editing', () => {
  const singleHtml = renderToStaticMarkup(
    React.createElement(ReorderList, {
      items: [sampleTracks[0]],
      editing: true,
      disabled: false,
      onMove: () => {},
      render: (item) => React.createElement('span', null, item.title),
    }),
  );
  assert.match(singleHtml, /data-reorder-control="up" disabled=""/);
  assert.match(singleHtml, /data-reorder-control="down" disabled=""/);
  assert.match(singleHtml, /data-reorder-control="grip" disabled=""/);

  const readOnlyHtml = renderToStaticMarkup(
    React.createElement(ReorderList, {
      items: sampleTracks,
      editing: false,
      disabled: false,
      onMove: () => {},
      render: (item) => React.createElement('span', null, item.title),
    }),
  );
  assert.doesNotMatch(readOnlyHtml, /sl-reorder-controls/);
  assert.doesNotMatch(readOnlyHtml, /sl-move-btn/);
  assert.doesNotMatch(readOnlyHtml, /sl-grip/);
});
