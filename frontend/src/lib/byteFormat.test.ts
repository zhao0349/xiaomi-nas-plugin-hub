import assert from 'node:assert/strict';
import test from 'node:test';
import { formatByteSize } from './byteFormat.ts';
import {
  formatBytes as formatDeviceManagerBytes,
  formatRateBps,
} from '../../../adapters/devicemanager/frontend/state/pollingAndFormat.ts';
import { formatDiagnosticsBytes } from './diagnosticsClient.ts';
import { formatStorageCapacity } from '../../../adapters/nvr/frontend/lib/nvrState.ts';
import { formatStorageBytes } from './pluginCardState.ts';
import { resolveDownloadTaskCardModel } from '../workbenches/download/model.ts';
import { formatBytes as formatMiCloudBytes } from '../workbenches/micloudbackup/types.ts';

const KIB = 1024;
const MIB = 1024 ** 2;
const GIB = 1024 ** 3;
const TIB = 1024 ** 4;
const PIB = 1024 ** 5;

test('formatByteSize handles zero, rounding modes, boundaries, capping, negatives, and non-finite inputs', () => {
  assert.equal(formatByteSize(0, { units: ['B', 'KiB'] }), '0 B');
  assert.equal(formatByteSize(-0, { units: ['B', 'KiB'] }), '0 B');
  assert.equal(formatByteSize(512.4, { units: ['B', 'KiB'] }), '512 B');
  assert.equal(formatByteSize(1023.6, { units: ['B', 'KiB'] }), '1024 B');
  assert.equal(formatByteSize(1023.6, { units: ['B', 'KiB'], roundBytes: false }), '1023.6 B');
  assert.equal(formatByteSize(1023.6, { units: ['B', 'KiB'], roundInput: true }), '1.0 KiB');
  assert.equal(formatByteSize(0.4, { units: ['B', 'KiB'], roundInput: true }), '0 B');
  assert.equal(formatByteSize(0.4, { units: ['B', 'KiB'], roundBytes: false }), '0.4 B');

  assert.equal(formatByteSize(-1, { units: ['B', 'KiB'], invalidFallback: 'N/A' }), 'N/A');
  assert.equal(
    formatByteSize(-1, { units: ['B', 'KiB'], invalidFallback: 'N/A', negativeHandling: 'clamp' }),
    '0 B',
  );
  assert.equal(formatByteSize(null, { units: ['B', 'KiB'], invalidFallback: 'N/A' }), 'N/A');
  assert.equal(formatByteSize(undefined, { units: ['B', 'KiB'], invalidFallback: 'N/A' }), 'N/A');
  assert.equal(formatByteSize(Number.NaN, { units: ['B', 'KiB'], invalidFallback: 'N/A' }), 'N/A');
  assert.equal(formatByteSize(Number.POSITIVE_INFINITY, { units: ['B', 'KiB'], invalidFallback: 'N/A' }), 'N/A');
  assert.equal(formatByteSize(Number.NEGATIVE_INFINITY, { units: ['B', 'KiB'], invalidFallback: 'N/A' }), 'N/A');

  assert.equal(formatByteSize(2 * MIB, { units: ['B', 'KiB'], decimals: 2 }), '2048.00 KiB');
  assert.equal(formatByteSize(2048, { units: ['B'] }), '2048 B');
});

test('micloudbackup formatBytes and formatDiagnosticsBytes share binary thresholds with distinct fallbacks', () => {
  for (const invalid of [Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY, -1, -1024]) {
    assert.equal(formatMiCloudBytes(invalid), '—');
    assert.equal(formatDiagnosticsBytes(invalid), '0 B');
  }
  assert.equal(formatMiCloudBytes(null), '—');
  assert.equal(formatMiCloudBytes(undefined), '—');

  const sharedCases: Array<[number, string]> = [
    [0, '0 B'],
    [12.6, '13 B'],
    [1023.6, '1024 B'],
    [KIB, '1.0 KiB'],
    [1536, '1.5 KiB'],
    [MIB - 1, '1024.0 KiB'],
    [MIB, '1.0 MiB'],
    [GIB, '1.00 GiB'],
    [2 * TIB, '2048.00 GiB'],
  ];
  for (const [input, expected] of sharedCases) {
    assert.equal(formatMiCloudBytes(input), expected);
    assert.equal(formatDiagnosticsBytes(input), expected);
  }
});

test('deviceManagerState formatBytes clamps negatives, uses KB-PB labels, and formats GB+ with two decimals', () => {
  assert.equal(formatDeviceManagerBytes(null), '不可用');
  assert.equal(formatDeviceManagerBytes(undefined), '不可用');
  assert.equal(formatDeviceManagerBytes(Number.NaN), '不可用');
  assert.equal(formatDeviceManagerBytes(Number.POSITIVE_INFINITY), '不可用');
  assert.equal(formatDeviceManagerBytes(Number.NEGATIVE_INFINITY), '不可用');
  assert.equal(formatDeviceManagerBytes('1024' as unknown as number), '不可用');

  assert.equal(formatDeviceManagerBytes(-1), '0 B');
  assert.equal(formatDeviceManagerBytes(-500 * MIB), '0 B');
  assert.equal(formatDeviceManagerBytes(0), '0 B');
  assert.equal(formatDeviceManagerBytes(1023.6), '1024 B');
  assert.equal(formatDeviceManagerBytes(KIB), '1.0 KB');
  assert.equal(formatDeviceManagerBytes(2.5 * MIB), '2.5 MB');
  assert.equal(formatDeviceManagerBytes(GIB), '1.00 GB');
  assert.equal(formatDeviceManagerBytes(1.5 * TIB), '1.50 TB');
  assert.equal(formatDeviceManagerBytes(2 * PIB), '2.00 PB');
  assert.equal(formatDeviceManagerBytes(2 * 1024 * PIB), '2048.00 PB');
});

test('deviceManagerState formatRateBps returns 不可用 without /s for invalid or non-finite inputs and preserves finite rates', () => {
  for (const invalid of [
    null,
    undefined,
    Number.NaN,
    Number.POSITIVE_INFINITY,
    Number.NEGATIVE_INFINITY,
    '1024' as unknown as number,
  ]) {
    assert.equal(formatRateBps(invalid), '不可用');
  }

  assert.equal(formatRateBps(-1), '0 B/s');
  assert.equal(formatRateBps(-500 * MIB), '0 B/s');
  assert.equal(formatRateBps(0), '0 B/s');
  assert.equal(formatRateBps(-0), '0 B/s');
  assert.equal(formatRateBps(1023.6), '1024 B/s');
  assert.equal(formatRateBps(KIB), '1.0 KB/s');
  assert.equal(formatRateBps(2.5 * MIB), '2.5 MB/s');
  assert.equal(formatRateBps(GIB), '1.00 GB/s');
  assert.equal(formatRateBps(1.5 * TIB), '1.50 TB/s');
  assert.equal(formatRateBps(2 * PIB), '2.00 PB/s');
});

test('pluginCardState formatStorageBytes uses KB-TB labels and two-tier adaptive decimals', () => {
  assert.equal(formatStorageBytes(null), '0 B');
  assert.equal(formatStorageBytes(undefined), '0 B');
  assert.equal(formatStorageBytes(Number.NaN), '0 B');
  assert.equal(formatStorageBytes(Number.POSITIVE_INFINITY), '0 B');
  assert.equal(formatStorageBytes(-10), '0 B');

  assert.equal(formatStorageBytes(0), '0 B');
  assert.equal(formatStorageBytes(512.4), '512 B');
  assert.equal(formatStorageBytes(1023.6), '1024 B');
  assert.equal(formatStorageBytes(KIB), '1.0 KB');
  assert.equal(formatStorageBytes(99.9 * KIB), '99.9 KB');
  assert.equal(formatStorageBytes(100 * KIB), '100 KB');
  assert.equal(formatStorageBytes(1.5 * MIB), '1.5 MB');
  assert.equal(formatStorageBytes(250 * GIB), '250 GB');
  assert.equal(formatStorageBytes(2 * TIB), '2.0 TB');
  assert.equal(formatStorageBytes(2048 * TIB), '2048 TB');
});

test('nvrState formatStorageCapacity preserves raw sub-1024 bytes and uses three-tier adaptive decimals', () => {
  assert.equal(formatStorageCapacity(null), '—');
  assert.equal(formatStorageCapacity(undefined), '—');
  assert.equal(formatStorageCapacity(Number.NaN), '—');
  assert.equal(formatStorageCapacity(Number.POSITIVE_INFINITY), '—');
  assert.equal(formatStorageCapacity(-1), '—');

  assert.equal(formatStorageCapacity(0), '0 B');
  assert.equal(formatStorageCapacity(12.5), '12.5 B');
  assert.equal(formatStorageCapacity(1023.6), '1023.6 B');
  assert.equal(formatStorageCapacity(KIB), '1.00 KiB');
  assert.equal(formatStorageCapacity(9.5 * KIB), '9.50 KiB');
  assert.equal(formatStorageCapacity(10 * KIB), '10.0 KiB');
  assert.equal(formatStorageCapacity(99.5 * MIB), '99.5 MiB');
  assert.equal(formatStorageCapacity(100 * MIB), '100 MiB');
  assert.equal(formatStorageCapacity(1.25 * GIB), '1.25 GiB');
  assert.equal(formatStorageCapacity(2 * TIB), '2.00 TiB');
  assert.equal(formatStorageCapacity(2048 * TIB), '2048 TiB');
});

test('pluginWorkbenches download card size formatting rounds upfront and caps at TiB with 1 decimal', () => {
  const baseTask = {
    sizeText: '--',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '0 B/s',
    etaText: '',
    serverConfirmedCompleted: false,
    status: 'transferring' as const,
    category: 'downloading' as const,
    savePath: '/downloads',
    peersText: '0',
  };

  const promoted = resolveDownloadTaskCardModel(
    {
      ...baseTask,
      id: 't1',
      name: 'edge-round',
      percent: 50,
      downloadedBytes: 1023.6,
      totalBytes: 2048 * TIB,
    },
    'qbittorrent',
  );
  assert.equal(promoted.sizeProgressText, '1.0 KiB / 2048.0 TiB');

  const estimated = resolveDownloadTaskCardModel(
    {
      ...baseTask,
      id: 't2',
      name: 'estimated-progress',
      percent: 50,
      totalBytes: 2 * GIB,
    },
    'motrix',
  );
  assert.equal(estimated.sizeProgressText, '1.0 GiB / 2.0 GiB');
});
