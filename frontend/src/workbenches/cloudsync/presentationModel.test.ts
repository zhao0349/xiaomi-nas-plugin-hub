import test from 'node:test';
import assert from 'node:assert/strict';
import {
  CLOUD_SYNC_HISTORY_DIRECTION_LABEL,
  CLOUD_SYNC_HISTORY_STATUS_META,
  formatCloudSyncBytes,
  formatCloudSyncTaskRuleSummary,
} from './presentationModel';

test('CloudSync presentationModel byte formatting, task rule summary chips, and history labels', () => {
  assert.equal(formatCloudSyncBytes(0), '0 B');
  assert.equal(formatCloudSyncBytes(512), '512 B');
  assert.equal(formatCloudSyncBytes(1536), '1.5 KB');
  assert.equal(formatCloudSyncBytes(5 * 1024 * 1024), '5.0 MB');
  assert.equal(formatCloudSyncBytes(2 * 1024 * 1024 * 1024), '2.00 GB');

  const chips = formatCloudSyncTaskRuleSummary({
    id: 't1',
    accountId: 'a1',
    name: 'Bidirectional Photos',
    direction: 'bidirectional',
    nasPath: '/nas/pool0/u10001/data/Photos',
    cloudPath: '/Photos',
    schedule: '6h',
    percent: 100,
    serverConfirmedCompleted: true,
    status: 'completed',
    lastRunText: 'ok',
    conflictPolicy: 'prefer_local',
    filters: {
      excludeGlobs: ['.DS_Store'],
      excludeExtensions: ['.tmp', '.part'],
      maxFileSizeBytes: 500 * 1024 * 1024,
    },
    uploadLimitKbps: 1024,
    downloadLimitKbps: 2048,
  });
  assert.deepEqual(chips, [
    '双向 · 本地优先',
    '排除 3 项',
    '单文件 ≤ 500.0 MB',
    '限速 ↑1024 / ↓2048 KB/s',
  ]);

  assert.equal(CLOUD_SYNC_HISTORY_STATUS_META.transferred.label, '已传输');
  assert.equal(CLOUD_SYNC_HISTORY_STATUS_META.skipped.label, '已跳过');
  assert.equal(CLOUD_SYNC_HISTORY_STATUS_META.conflicted.label, '冲突副本');
  assert.equal(CLOUD_SYNC_HISTORY_STATUS_META.failed.label, '失败');
  assert.equal(CLOUD_SYNC_HISTORY_DIRECTION_LABEL.upload, '上传');
  assert.equal(CLOUD_SYNC_HISTORY_DIRECTION_LABEL.download, '下载');
  assert.equal(CLOUD_SYNC_HISTORY_DIRECTION_LABEL.bidirectional, '双向');
});
