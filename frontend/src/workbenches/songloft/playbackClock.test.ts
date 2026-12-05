import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { Playback } from './TransportControls';
import { commandClock, reportedClock, secondsAt } from './playbackClock';

const playing: Playback = {
  state: 'playing', position: 10, duration: 120, mode: 'order', playlistName: '',
  song: { id: 1, title: 'Track', artist: '' }, positionEstimated: true,
};

test('advance between reports, ignore cached samples, and correct on a new observation', () => {
  let clock = reportedClock(null, playing, 0);
  assert.equal(secondsAt(clock, 10500), 20.5);
  const report = { ...playing, positionConfirmed: true, position: 17, positionSampledAtMs: 1000, positionSampleAgeMs: 500 };
  clock = reportedClock(clock, report, 11000);
  assert.equal(secondsAt(clock, 12000), 18.5);
  clock = reportedClock(clock, { ...report, positionSampleAgeMs: 6000 }, 16500);
  assert.equal(secondsAt(clock, 18000), 24.5);
  clock = reportedClock(clock, { ...report, position: 4, positionSampledAtMs: 8000 }, 19000);
  assert.equal(secondsAt(clock, 20000), 5.5);
});

test('a seek starts its clock on dispatch and stays paused when saved as a resume position', () => {
  let clock = reportedClock(null, playing, 0);
  clock = commandClock(clock, { name: 'seek', body: { position: 60 } }, 4000);
  clock = reportedClock(clock, { ...playing, positionConfirmed: true, positionSampledAtMs: 2000, positionSampleAgeMs: 3500 }, 6000);
  assert.equal(secondsAt(clock, 6500), 62.5);
  clock = commandClock(clock, { name: 'toggle', body: {} }, 7000);
  clock = reportedClock(clock, playing, 7100);
  assert.equal(secondsAt(clock, 7150), 63);
  clock = commandClock(clock, { name: 'seek', body: { position: 8 } }, 7200);
  assert.equal(secondsAt(clock, 10000), 8);
  clock = commandClock(clock, { name: 'toggle', body: {} }, 11000);
  assert.equal(secondsAt(clock, 12100), 9.1);
});
