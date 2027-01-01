import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  DEFAULT_PCBACKUP_RETENTION_POLICY,
  PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE,
  PCBACKUP_RETENTION_MODE_OPTIONS,
  buildDefaultLanHttpsNasUrl,
  buildPcBackupDeviceDisplayLabels,
  formatPcBackupRetentionLabel,
  formatRemainingPairingSeconds,
  getSelectableDevices,
  getSelectableSourcesForDevice,
  resolvePcBackupJobPresentation,
} from './model.ts';
import { PcBackupWorkbench, hasActivePcBackupJobs } from '../PcBackupWorkbench.tsx';

function assertNoDemoComparisonCopy(html: string, label: string) {
  for (const term of ['真实设备模式', '演示', '伪造', '演练']) {
    assert.ok(!html.includes(term), `${label} live HTML leaked demo-comparison term: ${term}`);
  }
}

test('PCBackup paired devices, authorized source selection, and phase presentation', () => {
  assert.ok(PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE.includes('SMB'));

  assert.equal(buildDefaultLanHttpsNasUrl('http://192.168.31.10:8080/apps/pcbackup', 18443), 'https://192.168.31.10:18443');
  assert.equal(buildDefaultLanHttpsNasUrl('https://[fd00::1]:443/', 18443), 'https://[fd00::1]:18443');
  assert.equal(buildDefaultLanHttpsNasUrl('file:///C:/index.html', 18443), 'https://nas.local:18443');
  assert.equal(formatRemainingPairingSeconds(1605, 1000), '10 分 05 秒');

  const devs = [
    {
      deviceId: 'pc-1',
      deviceName: 'Office-PC',
      clientVersion: '0.1.0',
      protocolVersion: 1,
      createdAt: 100,
      lastSeenAt: 200,
      online: true,
      revoked: false,
      authorizedSources: [
        { sourceId: 's-ok', displayName: 'Work', displayPath: 'D:\\Work', available: true, revoked: false },
        { sourceId: 's-rev', displayName: 'Old', displayPath: 'D:\\Old', available: true, revoked: true },
      ],
    },
    {
      deviceId: 'pc-2',
      deviceName: 'Revoked-PC',
      clientVersion: '0.1.0',
      protocolVersion: 1,
      createdAt: 100,
      lastSeenAt: 200,
      online: false,
      revoked: true,
      authorizedSources: [],
    },
  ];
  assert.deepEqual(getSelectableDevices(devs).map((d) => d.deviceId), ['pc-1']);
  assert.deepEqual(getSelectableSourcesForDevice(devs[0]).map((s) => s.sourceId), ['s-ok']);

  const uniqueLabels = buildPcBackupDeviceDisplayLabels([
    { deviceId: 'pc-a1b2c3d4e5f6', deviceName: 'Xiaomi-Book-Pro-16' },
    { deviceId: 'pc-998877665544', deviceName: 'Render-Workstation' },
  ]);
  assert.equal(uniqueLabels.get('pc-a1b2c3d4e5f6'), 'Xiaomi-Book-Pro-16');
  assert.equal(uniqueLabels.get('pc-998877665544'), 'Render-Workstation');

  const duplicateLabels = buildPcBackupDeviceDisplayLabels([
    { deviceId: 'pc-a1b2c3d4e5f6', deviceName: 'Xiaomi-Book-Pro-16' },
    { deviceId: 'pc-998877665544', deviceName: 'Xiaomi-Book-Pro-16' },
    { deviceId: 'pc-112233445566', deviceName: 'Render-Workstation' },
  ]);
  assert.equal(duplicateLabels.get('pc-a1b2c3d4e5f6'), 'Xiaomi-Book-Pro-16 (#e5f6)');
  assert.equal(duplicateLabels.get('pc-998877665544'), 'Xiaomi-Book-Pro-16 (#5544)');
  assert.equal(duplicateLabels.get('pc-112233445566'), 'Render-Workstation');

  const collidingSuffixLabels = buildPcBackupDeviceDisplayLabels([
    { deviceId: 'pc-office-01', deviceName: 'Work-PC' },
    { deviceId: 'pc-home-01', deviceName: 'Work-PC' },
  ]);
  assert.equal(collidingSuffixLabels.get('pc-office-01'), 'Work-PC (#ice-01)');
  assert.equal(collidingSuffixLabels.get('pc-home-01'), 'Work-PC (#ome-01)');
  assert.notEqual(
    collidingSuffixLabels.get('pc-office-01'),
    collidingSuffixLabels.get('pc-home-01'),
  );

  const trimmedDuplicateLabels = buildPcBackupDeviceDisplayLabels([
    { deviceId: 'pc-1', deviceName: 'Office-PC' },
    { deviceId: 'pc-2', deviceName: ' Office-PC ' },
  ]);
  assert.equal(trimmedDuplicateLabels.get('pc-1'), 'Office-PC (#1)');
  assert.equal(trimmedDuplicateLabels.get('pc-2'), 'Office-PC (#2)');

  const baseJob = {
    id: 'j1',
    pcName: 'Office-PC',
    sourcePath: 'D:\\Work',
    nasTargetPath: '/nas/pool0/u10001/data/Work',
    scheduleLabel: '每 6 小时增量同步',
    addedFiles: 1,
    modifiedFiles: 0,
    unchangedFiles: 2,
    transferredBytesText: '10 KB / 10 KB',
    percent: 100,
    serverConfirmedCompleted: false,
    status: 'confirming' as const,
    phase: 'confirming' as const,
    lastSyncAt: 'confirming',
  };
  assert.equal(resolvePcBackupJobPresentation(baseJob).progress.tone, 'primary');
  const partial = resolvePcBackupJobPresentation({ ...baseJob, phase: 'completed_with_warnings' });
  assert.equal(partial.badgeTone, 'warning');
  assert.equal(partial.progress.isIndeterminateConfirm, false);
  assert.equal(resolvePcBackupJobPresentation({ ...baseJob, serverConfirmedCompleted: true, phase: 'completed', status: 'completed' }).badgeTone, 'success');
  assert.equal(resolvePcBackupJobPresentation({ ...baseJob, localPaused: true }).badgeLabel, 'Windows 本机已暂停');
  assert.equal(resolvePcBackupJobPresentation({ ...baseJob, deviceRevoked: true }).badgeLabel, '设备已吊销');

  assert.equal(DEFAULT_PCBACKUP_RETENTION_POLICY.mode, 'off');
  assert.equal(PCBACKUP_RETENTION_MODE_OPTIONS.length, 3);
  assert.equal(PCBACKUP_RETENTION_MODE_OPTIONS[0].value, 'off');
  assert.equal(formatPcBackupRetentionLabel({ mode: 'off', maxVersions: 10, retentionDays: 30 }), '未开启历史版本');
  assert.equal(formatPcBackupRetentionLabel({ mode: 'count', maxVersions: 8, retentionDays: 30 }), '保留最近 8 个历史版本');
  assert.equal(formatPcBackupRetentionLabel({ mode: 'days', maxVersions: 10, retentionDays: 45 }), '保留 45 天内历史版本');
  assert.equal(formatPcBackupRetentionLabel(undefined), '未开启历史版本');

  const pcbLiveHtml = renderToStaticMarkup(React.createElement(PcBackupWorkbench));
  assertNoDemoComparisonCopy(pcbLiveHtml, 'PcBackupWorkbench');
  assert.ok(pcbLiveHtml.includes('data-testid="pcbackup-companion-release-box"'));
  assert.ok(pcbLiveHtml.includes('data-testid="pcbackup-devices-panel"'));
  assert.ok(!pcbLiveHtml.includes('X-PCBackup-Companion-Token'));
  assert.equal(hasActivePcBackupJobs([]), false);
  assert.equal(hasActivePcBackupJobs([{ status: 'transferring', phase: 'queued' }]), true);
  assert.equal(hasActivePcBackupJobs([{ status: 'confirming', phase: 'confirming' }]), true);
  assert.equal(hasActivePcBackupJobs([{ status: 'error', phase: 'scanning' }]), true);
  assert.equal(
    hasActivePcBackupJobs([{ status: 'completed', phase: 'hashing' }]),
    true,
  );
  assert.equal(
    hasActivePcBackupJobs([
      { status: 'completed', phase: 'queued', pendingCommand: { status: 'dispatched' } },
    ]),
    true,
  );
  assert.equal(
    hasActivePcBackupJobs([
      { status: 'completed', phase: 'queued', pendingCommand: { status: 'acknowledged' } },
    ]),
    true,
  );
  assert.equal(
    hasActivePcBackupJobs([
      { status: 'completed', phase: 'queued', pendingCommand: { status: 'running' } },
    ]),
    true,
  );
  assert.equal(
    hasActivePcBackupJobs([
      { status: 'completed', phase: 'completed', pendingCommand: { status: 'completed' } },
      { status: 'paused', phase: 'paused', pendingCommand: null },
      { status: 'completed', phase: 'completed_with_warnings', pendingCommand: null },
      { status: 'error', phase: 'queued', pendingCommand: null },
    ]),
    false,
  );
});
