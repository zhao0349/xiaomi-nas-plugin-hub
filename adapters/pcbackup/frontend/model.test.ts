import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  buildDefaultLanHttpsNasUrl,
  DEFAULT_PCBACKUP_RETENTION_POLICY,
  formatRemainingPairingSeconds,
  getSelectableDevices,
  getSelectableSourcesForDevice,
  hasActivePcBackupJobs,
  PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE,
} from './model';
import { PcBackupWorkbench } from './PcBackupWorkbench';

const FORBIDDEN_DEMO_COPY_PATTERN = /演示数据|示例数据|假数据|模拟数据|演示模式对比/;

test('PCBackup paired devices, authorized source selection, and workbench static markup', () => {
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

  assert.equal(DEFAULT_PCBACKUP_RETENTION_POLICY.mode, 'off');

  const pcbLiveHtml = renderToStaticMarkup(React.createElement(PcBackupWorkbench));
  assert.equal(FORBIDDEN_DEMO_COPY_PATTERN.test(pcbLiveHtml), false, 'PcBackupWorkbench should not contain demo copy');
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
