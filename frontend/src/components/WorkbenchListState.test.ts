import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { WorkbenchListState } from './WorkbenchListState.tsx';

const baseProps = {
  loadingText: '正在读取任务列表…',
  errorText: '尚未获取到任务列表，请刷新重试。',
  emptyText: '当前暂无任务。',
  testId: 'sample-live-empty-state',
};

test('WorkbenchListState renders accessible loading state when empty and loading', () => {
  const initialHtml = renderToStaticMarkup(
    React.createElement(
      WorkbenchListState,
      {
        ...baseProps,
        isLoading: true,
        isLoaded: false,
        isEmpty: true,
      },
      React.createElement('div', null, 'row-1'),
    ),
  );

  assert.ok(initialHtml.includes('class="hg-modal-info-box"'));
  assert.ok(initialHtml.includes('role="status"'));
  assert.ok(initialHtml.includes('aria-busy="true"'));
  assert.ok(initialHtml.includes('data-testid="sample-live-empty-state"'));
  assert.ok(initialHtml.includes('class="hg-spin"'));
  assert.ok(initialHtml.includes(baseProps.loadingText));
  assert.ok(!initialHtml.includes(baseProps.errorText));
  assert.ok(!initialHtml.includes(baseProps.emptyText));
  assert.ok(!initialHtml.includes('row-1'));

  const refreshEmptyHtml = renderToStaticMarkup(
    React.createElement(WorkbenchListState, {
      ...baseProps,
      isLoading: true,
      isLoaded: true,
      isEmpty: true,
    }),
  );
  assert.ok(refreshEmptyHtml.includes('role="status"'));
  assert.ok(refreshEmptyHtml.includes('aria-busy="true"'));
  assert.ok(refreshEmptyHtml.includes(baseProps.loadingText));
  assert.ok(!refreshEmptyHtml.includes(baseProps.emptyText));
});

test('WorkbenchListState renders error state only when settled, unloaded, and empty', () => {
  const html = renderToStaticMarkup(
    React.createElement(WorkbenchListState, {
      ...baseProps,
      isLoading: false,
      isLoaded: false,
      isEmpty: true,
    }),
  );

  assert.ok(html.includes('class="hg-modal-info-box"'));
  assert.ok(html.includes('data-testid="sample-live-empty-state"'));
  assert.ok(html.includes(baseProps.errorText));
  assert.ok(!html.includes('role="status"'));
  assert.ok(!html.includes('aria-busy="true"'));
  assert.ok(!html.includes('hg-spin'));
  assert.ok(!html.includes(baseProps.loadingText));
  assert.ok(!html.includes(baseProps.emptyText));
});

test('WorkbenchListState renders empty state when settled, loaded, and empty', () => {
  const html = renderToStaticMarkup(
    React.createElement(WorkbenchListState, {
      ...baseProps,
      isLoading: false,
      isLoaded: true,
      isEmpty: true,
    }),
  );

  assert.ok(html.includes('class="hg-modal-info-box"'));
  assert.ok(html.includes('data-testid="sample-live-empty-state"'));
  assert.ok(html.includes(baseProps.emptyText));
  assert.ok(!html.includes('role="status"'));
  assert.ok(!html.includes('aria-busy="true"'));
  assert.ok(!html.includes(baseProps.loadingText));
  assert.ok(!html.includes(baseProps.errorText));
});

test('WorkbenchListState renders content when non-empty, preserving rows during refreshes', () => {
  const steadyHtml = renderToStaticMarkup(
    React.createElement(
      WorkbenchListState,
      {
        ...baseProps,
        isLoading: false,
        isLoaded: true,
        isEmpty: false,
      },
      React.createElement('div', { 'data-testid': 'task-row' }, 'active-task'),
    ),
  );
  assert.ok(steadyHtml.includes('data-testid="task-row"'));
  assert.ok(steadyHtml.includes('active-task'));
  assert.ok(!steadyHtml.includes('hg-modal-info-box'));
  assert.ok(!steadyHtml.includes(baseProps.loadingText));
  assert.ok(!steadyHtml.includes(baseProps.errorText));
  assert.ok(!steadyHtml.includes(baseProps.emptyText));

  const refreshingHtml = renderToStaticMarkup(
    React.createElement(
      WorkbenchListState,
      {
        ...baseProps,
        isLoading: true,
        isLoaded: true,
        isEmpty: false,
      },
      React.createElement('div', { 'data-testid': 'task-row' }, 'active-task'),
    ),
  );
  assert.ok(refreshingHtml.includes('active-task'));
  assert.ok(!refreshingHtml.includes(baseProps.loadingText));

  const noticeOnlyHtml = renderToStaticMarkup(
    React.createElement(WorkbenchListState, {
      ...baseProps,
      isLoading: false,
      isLoaded: true,
      isEmpty: false,
    }),
  );
  assert.equal(noticeOnlyHtml, '');
});
