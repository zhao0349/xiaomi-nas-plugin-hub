import test from 'node:test';
import assert from 'node:assert/strict';
import {
  applyBatchDeviceOutcome,
  applyOnvifResolveToDraft,
  buildNvrPageNumbers,
  buildProbeCameraRequestBody,
  buildSaveCameraRequestBody,
  formatClockTime,
  mergePendingBatchOutcomes,
  playbackSecondsToWallTime,
  recordingDayStartMs,
  recordingLocalTimeToIso,
  resolveBatchDeviceCredentials,
  resolveOnvifSelectionAction,
  resolveRtspEditPasswordPolicy,
  selectPendingBatchDevices,
  selectVisibleNvrPageItems,
  wallTimeToPlaybackSeconds,
  type NvrCameraDraft,
  type NvrCameraItem,
} from './nvrState';
import { attachNvrVideoPlayer, nvrVodBufferPolicy, type NvrVideoPlayerStatus } from './nvrPlayer';
import { prepareNvrRange, preparationPollDelayMs } from './nvrPreparation';
import {
  computePlaybackWindowSeconds,
  exclusiveEndMs,
  loadPlaybackClip,
  playbackLeadSeconds,
  recentPlaybackBounds,
  seekInPlaybackClip,
} from './nvrContinuousPlayback';

function makeCamera(overrides: Partial<NvrCameraItem> = {}): NvrCameraItem {
  return {
    id: 'cam-entrance',
    name: '玄关门口',
    enabled: true,
    recordingEnabled: true,
    online: true,
    recording: true,
    mainUrlMasked: 'rtsp://192.168.31.120:554/***',
    subUrlMasked: 'rtsp://192.168.31.120:554/***',
    hasMainCredentials: true,
    hasSubCredentials: true,
    audioEnabled: true,
    probed: {
      probedAt: '2026-11-30T08:00:00Z',
      main: {
        available: true,
        videoCodec: 'hevc',
        width: 2560,
        height: 1440,
        fps: 20,
        audioCodec: 'pcm_alaw',
        audioSampleRate: 8000,
        audioChannels: 1,
        error: null,
      },
      sub: {
        available: true,
        videoCodec: 'h264',
        width: 640,
        height: 360,
        fps: 15,
        audioCodec: 'pcm_alaw',
        audioSampleRate: 8000,
        audioChannels: 1,
        error: null,
      },
      error: null,
    },
    ...overrides,
  };
}

test('RTSP edit password policy and request builders keep vs require credentials cleanly', () => {
  const existingCam = makeCamera({
    mainUrlMasked: 'rtsp://192.168.31.120:554/***',
    subUrlMasked: 'rtsp://192.168.31.120:554/***',
    hasMainCredentials: true,
    hasSubCredentials: true,
  });

  // Same host, blank password -> keepMainPassword: true, mainPassword omitted
  const sameHostPolicy = resolveRtspEditPasswordPolicy({
    isEditing: true,
    originalMaskedUrl: existingCam.mainUrlMasked,
    draftUrl: '',
    urlDirty: false,
    hasExistingCredentials: true,
    draftUsername: '',
  });
  assert.equal(sameHostPolicy.canKeepExistingPassword, true);
  assert.equal(sameHostPolicy.requiresPasswordReentry, false);

  for (const [scheme, port, canKeep] of [
    ['rtsp', 554, true],
    ['rtsps', 322, true],
    ['rtsps', 554, false],
  ] as const) {
    const policy = resolveRtspEditPasswordPolicy({
      isEditing: true,
      originalMaskedUrl: `${scheme}://camera/***`,
      draftUrl: `${scheme}://camera:${port}/stream`,
      urlDirty: true,
      hasExistingCredentials: true,
      draftUsername: '',
    });
    assert.equal(policy.canKeepExistingPassword, canKeep);
    assert.equal(policy.requiresPasswordReentry, !canKeep);
  }

  const keepDraft: NvrCameraDraft = {
    id: existingCam.id,
    name: '大门口（改名）',
    mainUrl: '',
    mainUrlDirty: false,
    mainUsername: '',
    mainPassword: '',
    subUrl: '',
    subUrlDirty: false,
    subCleared: false,
    subUsername: '',
    subPassword: '',
    enabled: true,
    recordingEnabled: true,
    audioEnabled: true,
  };
  const saveKeepBody = buildSaveCameraRequestBody(keepDraft, existingCam);
  assert.equal(saveKeepBody.keepMainPassword, true);
  assert.equal('mainPassword' in saveKeepBody, false);
  assert.equal('mainUrl' in saveKeepBody, false);

  // Changed host -> requiresPasswordReentry: true, canKeepExistingPassword: false
  const changedHostPolicy = resolveRtspEditPasswordPolicy({
    isEditing: true,
    originalMaskedUrl: existingCam.mainUrlMasked,
    draftUrl: 'rtsp://192.168.31.222:554/stream1',
    urlDirty: true,
    hasExistingCredentials: true,
    draftUsername: 'admin',
  });
  assert.equal(changedHostPolicy.urlHostChanged, true);
  assert.equal(changedHostPolicy.requiresPasswordReentry, true);
  assert.equal(changedHostPolicy.canKeepExistingPassword, false);

  // Clearing sub-stream + probe payload
  const clearSubDraft: NvrCameraDraft = {
    ...keepDraft,
    subCleared: true,
    subUrl: '',
    mainUrlDirty: true,
    mainUrl: 'rtsp://192.168.31.120:554/h264Preview_01_main',
    mainUsername: 'admin',
    mainPassword: 'secret',
  };
  const clearSave = buildSaveCameraRequestBody(clearSubDraft, existingCam);
  assert.equal(clearSave.subUrl, '');
  assert.equal(clearSave.keepMainPassword, false);
  assert.equal(clearSave.mainPassword, 'secret');

  const probeBody = buildProbeCameraRequestBody(clearSubDraft, existingCam);
  assert.equal(probeBody.cameraId, existingCam.id);
  assert.equal(probeBody.subUrl, '');
  assert.equal(probeBody.mainPassword, 'secret');
});


test('range playback follows real wall time across physical files and gaps', () => {
  const entries = [
    { recordingId: 'first', startTime: '2026-12-01T10:00:00+08:00', endTime: '2026-12-01T10:00:30+08:00', mediaStartSec: 0, mediaEndSec: 30 },
    { recordingId: 'second', startTime: '2026-12-01T10:00:30+08:00', endTime: '2026-12-01T10:01:00+08:00', mediaStartSec: 30, mediaEndSec: 60 },
    { recordingId: 'after-gap', startTime: '2026-12-01T10:02:00+08:00', endTime: '2026-12-01T10:02:30+08:00', mediaStartSec: 60, mediaEndSec: 90 },
  ];
  assert.deepEqual(playbackSecondsToWallTime(entries, 30), { recordingId: 'second', timeMs: Date.parse(entries[1].startTime) });
  assert.deepEqual(playbackSecondsToWallTime(entries, 65), { recordingId: 'after-gap', timeMs: Date.parse('2026-12-01T10:02:05+08:00') });
  assert.equal(wallTimeToPlaybackSeconds(entries, Date.parse('2026-12-01T10:01:20+08:00')), 60);
  assert.equal(wallTimeToPlaybackSeconds(entries, Date.parse('2026-12-01T10:02:05+08:00')), 65);
  assert.equal(wallTimeToPlaybackSeconds(entries, Date.parse(entries[2].endTime)), null);
});

test('recording clocks and exports use the NAS timezone instead of the phone timezone', () => {
  assert.equal(formatClockTime('2026-12-01T14:04:01+08:00'), '14:04:01');
  assert.equal(formatClockTime('2026-12-01T06:04:01Z', 'Asia/Shanghai'), '14:04:01');
  assert.equal(recordingLocalTimeToIso('2026-12-01', '14:04:01', 'Asia/Shanghai'), '2026-12-01T06:04:01.000Z');
  assert.equal(recordingLocalTimeToIso('2026-12-01', '14:04', null, '+08:00'), '2026-12-01T06:04:00.000Z');
  assert.equal(recordingLocalTimeToIso('2026-02-30', '10:00', 'Asia/Shanghai'), null);
  assert.equal(recordingLocalTimeToIso('2026-03-08', '02:30', 'America/New_York'), null);
  assert.equal(recordingLocalTimeToIso('2026-11-01', '01:30', 'America/New_York'), null);
  assert.equal(recordingLocalTimeToIso('2026-04-05', '01:45', 'Australia/Lord_Howe'), null);
  assert.equal(recordingLocalTimeToIso('2026-03-08', '00:00', 'America/Havana'), null);
  assert.equal(recordingLocalTimeToIso('2026-11-01', '00:00', 'America/Havana'), null);
  assert.equal(recordingLocalTimeToIso('2026-11-01', '02:15', 'America/New_York'), '2026-11-01T07:15:00.000Z');
});

test('playback calendar days start at the first instant even when midnight is skipped or repeated', () => {
  assert.equal(recordingDayStartMs('2026-03-08', 'America/Havana', -300), Date.parse('2026-03-08T05:00:00Z'));
  assert.equal(recordingDayStartMs('2026-11-01', 'America/Havana', -300), Date.parse('2026-11-01T04:00:00Z'));
  for (const zone of ['Asia/Shanghai', 'unknown NAS zone']) {
    assert.equal(recordingDayStartMs('2026-03-08', zone, 480), Date.parse('2026-03-07T16:00:00Z'));
  }
});

test('continuous HLS skips gaps across midnight and resumes after the sealed fractional boundary', async () => {
  const previous = globalThis.fetch;
  const ctx = { pluginId: 'nvr' as const, basePath: '/apps/nvr', marketPath: '/', sessionToken: 'fixture',
    csrfToken: 'fixture', sessionHeaderName: 'X-Nvr-Session' };
  const requested = Date.parse('2026-12-01T15:59:59Z');
  const startTime = '2026-12-01T16:00:02.000Z';
  const endTime = '2026-12-01T16:00:32.000425Z';
  let resumeFrom: string | undefined;
  const calls: string[] = [];
  globalThis.fetch = async (input, init) => {
    const url = new URL(String(input), 'https://nas.example');
    calls.push(url.pathname);
    if (url.pathname.endsWith('/locate')) {
      assert.equal(url.searchParams.get('from'), new Date(requested).toISOString());
      return new Response(JSON.stringify({ok: true, segment: {id: 'next-day', startTime, endTime}}));
    }
    assert.equal(url.pathname, '/apps/nvr/api/recordings/prepare-playback');
    const body = JSON.parse(String(init?.body));
    assert.equal(body.from, startTime);
    assert.equal(body.continuous, true);
    assert.equal(Date.parse(body.to) - Date.parse(body.from), 30000);
    return new Response(JSON.stringify({ok: true, jobId: 'ready-range', state: 'ready',
      mediaUrl: 'media/prepared/ready-range/index.m3u8', resumeFrom,
      entries: [
        {recordingId: 'next-day', startTime, endTime, mediaStartSec: 0, mediaEndSec: 30},
        {recordingId: 'overlap', startTime: '2026-12-01T16:00:29Z', endTime: '2026-12-01T16:00:31Z',
          mediaStartSec: 30, mediaEndSec: 32},
      ]}));
  };
  try {
    const signal = new AbortController().signal;
    const clip = await loadPlaybackClip(ctx, 'cam1', undefined, requested, 4, signal);
    assert.equal(clip?.startMs, Date.parse(startTime));
    assert.equal(clip?.nextMs, Date.parse(endTime) + 1);
    assert.equal(clip?.initialSeekSec, 0);
    assert.deepEqual(seekInPlaybackClip(clip!, Date.parse(startTime) + 3000),
      { targetMs: Date.parse(startTime) + 3000, offset: 3 });
    assert.equal(seekInPlaybackClip(clip!, clip!.nextMs), null);
    assert.equal(exclusiveEndMs(startTime), Date.parse(startTime));
    assert.equal(playbackLeadSeconds(4), 4 * playbackLeadSeconds(1));
    // A calendar selection does not cross the selected day's upper boundary.
    assert.equal(await loadPlaybackClip(ctx, 'cam1', undefined, requested, 1, signal, requested + 1000), null);
    assert.equal(calls.filter(path => path.endsWith('/prepare-playback')).length, 1);
    // The next recording can start after the media ends and after a gap.
    resumeFrom = '2026-12-01T16:00:34.125300Z';
    const split = await loadPlaybackClip(ctx, 'cam1', undefined, requested, 4, signal);
    assert.equal(split?.nextMs, Date.parse(resumeFrom) + 1);
  } finally { globalThis.fetch = previous; }
});

test('the playback axis starts at the first playable moment within 30 NAS calendar days', async () => {
  const cutoff = Date.parse('2026-11-02T00:00:00+08:00');
  const midnight = new Date(cutoff).toISOString();
  const old = '2026-10-01T00:00:00Z', last = '2026-12-01T09:00:00Z';
  const later = '2026-11-04T09:00:00Z';
  const unused = () => { throw new Error('locate was unnecessary'); };
  assert.deepEqual(await recentPlaybackBounds(old, midnight, cutoff, unused), { firstStart: null, lastEnd: null });
  assert.deepEqual(await recentPlaybackBounds(later, last, cutoff, unused), { firstStart: later, lastEnd: last });
  assert.deepEqual(await recentPlaybackBounds(old, last, cutoff, async at => {
    assert.equal(at, cutoff); return { startTime: '2026-11-01T23:59:45+08:00' };
  }), { firstStart: midnight, lastEnd: last });
  assert.deepEqual(await recentPlaybackBounds(old, last, cutoff, async () => ({ startTime: later })),
    { firstStart: later, lastEnd: last });
});


test('MP4 metadata and network recovery preserve position, speed and the latest play intent', async (t) => {
  class FakeVideo extends EventTarget {
    currentTime = 0; playbackRate = 1; muted = false; playsInline = false; paused = false; ended = false; src = '';
    load() {} pause() { this.paused = true; } play() { this.paused = false; return Promise.resolve(); }
    removeAttribute() { this.src = ''; }
  }
  const video = new FakeVideo();
  const network = new EventTarget();
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, 'window');
  Object.defineProperty(globalThis, 'window', { configurable: true, value: network });
  t.after(() => {
    if (previousWindow) Object.defineProperty(globalThis, 'window', previousWindow);
    else Reflect.deleteProperty(globalThis, 'window');
  });
  let wantsPlayback = true;
  const handle = attachNvrVideoPlayer({ video: video as unknown as HTMLVideoElement, kind: 'mp4',
    sourceUrl: '/file.mp4', isLive: false, muted: false, initialSeekSec: 12, playbackRate: 1,
    shouldResume: () => wantsPlayback, ensureSession: async () => true });
  video.dispatchEvent(new Event('loadedmetadata'));
  assert.equal(video.currentTime, 12);
  handle.setPlaybackRate(2);
  video.currentTime = 45;
  video.dispatchEvent(new Event('loadedmetadata'));
  assert.equal(video.currentTime, 45);
  assert.equal(video.playbackRate, 2);
  video.dispatchEvent(new Event('error'));
  await new Promise<void>((resolve) => setImmediate(resolve));
  video.currentTime = 0;
  video.dispatchEvent(new Event('loadedmetadata'));
  assert.equal(video.currentTime, 45);
  assert.equal(video.playbackRate, 2);
  video.dispatchEvent(new Event('playing'));
  video.pause();
  wantsPlayback = false;
  video.dispatchEvent(new Event('error'));
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(video.paused, true, 'renewing media authorization must not unpause the user');
  await video.play();
  wantsPlayback = true;
  network.dispatchEvent(new Event('offline'));
  network.dispatchEvent(new Event('online'));
  // A pause while the reconnect is awaiting the session supersedes the pre-outage state.
  video.pause();
  wantsPlayback = false;
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(video.paused, true, 'network recovery must respect a newer pause');
  handle.destroy();

  // Native media can fail before the first frame, while paused still reads true.
  const firstFrame = new FakeVideo();
  firstFrame.paused = true;
  let attempts = 0;
  firstFrame.play = async () => { attempts++; };
  const original = attachNvrVideoPlayer({ video: firstFrame as unknown as HTMLVideoElement, kind: 'mp4',
    sourceUrl: '/original.mp4', isLive: false, muted: true, ensureSession: async () => true });
  firstFrame.dispatchEvent(new Event('error'));
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(attempts, 2, 'renewing before the first frame retries the requested playback');
  network.dispatchEvent(new Event('offline'));
  network.dispatchEvent(new Event('online'));
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(attempts, 3);
  firstFrame.dispatchEvent(new Event('playing'));
  firstFrame.dispatchEvent(new Event('pause'));
  firstFrame.dispatchEvent(new Event('error'));
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(attempts, 3, 'renewing a paused native player leaves it paused');
  original.destroy();
});

test('range preparation releases a cancelled subscription and reports the backend failure message', async () => {
  const originalFetch = globalThis.fetch;
  const calls: string[] = [];
  const controller = new AbortController();
  const ctx = { pluginId: 'nvr' as const, basePath: '/apps/nvr', marketPath: '/', sessionToken: 'fixture',
    csrfToken: 'fixture', sessionHeaderName: 'X-Nvr-Session' };
  let failed = false;
  globalThis.fetch = async (input) => {
    const url = String(input);
    calls.push(url);
    return new Response(JSON.stringify({ ok: true, jobId: 'owned-subscription',
      state: failed ? 'failed' : 'queued', error: failed ? { code: 'NVR_RANGE_TOO_LARGE', message: '请选择更短的录像范围' } : null }),
    { headers: { 'Content-Type': 'application/json' } });
  };
  try {
    const body = { cameraId: 'cam1', from: '2026-12-01T00:00:00Z', to: '2026-12-01T00:05:00Z' };
    await assert.rejects(prepareNvrRange(ctx, 'playback', body, controller.signal, () => controller.abort()),
      { name: 'AbortError' });
    assert.deepEqual(calls, ['/apps/nvr/api/recordings/prepare-playback', '/apps/nvr/api/recordings/cancel-preparation']);
    failed = true;
    await assert.rejects(prepareNvrRange(ctx, 'export', body, new AbortController().signal), /请选择更短的录像范围/);
    assert.equal(calls.filter((path) => path.endsWith('/cancel-preparation')).length, 2);
  } finally { globalThis.fetch = originalFetch; }
});


test('selectVisibleNvrPageItems switches to compact page indicator when level 0 overflows narrow viewports', () => {
  assert.deepEqual(buildNvrPageNumbers(5, 20, 0), [1, 'gap-5', 5, 'gap-20', 20]);
  assert.deepEqual(selectVisibleNvrPageItems(1234, 5678, 150), { compact: true, items: [] });
  assert.deepEqual(selectVisibleNvrPageItems(15, 30, 170), {
    compact: false,
    items: [1, 'gap-15', 15, 'gap-30', 30],
  });
  const wide = selectVisibleNvrPageItems(15, 30, 480);
  assert.equal(wide.compact, false);
  assert.ok(wide.items.includes(14) && wide.items.includes(16));
});


test('computePlaybackWindowSeconds, preparationPollDelayMs and nvrVodBufferPolicy align windows and buffers', () => {
  assert.deepEqual([0, 1, 2, 3, 10].map(preparationPollDelayMs), [200, 350, 500, 1000, 1000]);
  assert.deepEqual(nvrVodBufferPolicy(0.5), { backBufferLength: 10, maxBufferLength: 30, maxMaxBufferLength: 60 });
  assert.deepEqual(nvrVodBufferPolicy(1), { backBufferLength: 10, maxBufferLength: 30, maxMaxBufferLength: 60 });
  assert.deepEqual(nvrVodBufferPolicy(2), { backBufferLength: 10, maxBufferLength: 60, maxMaxBufferLength: 90 });
  assert.deepEqual(nvrVodBufferPolicy(4), { backBufferLength: 10, maxBufferLength: 60, maxMaxBufferLength: 90 });

  const start = Date.parse('2026-12-01T10:00:00Z');
  const seg30 = { endTime: '2026-12-01T10:00:30Z', durationSec: 30, fileSize: 3 * 1024 * 1024 };
  assert.equal(computePlaybackWindowSeconds(seg30, start, 1, false), 30);
  assert.equal(computePlaybackWindowSeconds(seg30, start + 25_000, 1, false), 35);
  assert.equal(computePlaybackWindowSeconds({ endTime: '2026-12-01T10:03:00Z', durationSec: 180, fileSize: 18 * 1024 * 1024 }, start, 1, false), 30);
  assert.equal(computePlaybackWindowSeconds(seg30, start, 1, true), 150);
  assert.equal(computePlaybackWindowSeconds(seg30, start, 2, true), 240);
  assert.equal(computePlaybackWindowSeconds(seg30, start + 20_000, 1, true), 130);
  const highBitrate = { endTime: '2026-12-01T10:00:30Z', durationSec: 30, fileSize: 120 * 1024 * 1024 };
  assert.equal(computePlaybackWindowSeconds(highBitrate, start, 1, true), 12);
});

test('VOD player surfaces NotAllowedError, retries AbortError, syncs unexpected pause, and recovers buffer stalls', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'] });
  const network = new EventTarget();
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, 'window');
  Object.defineProperty(globalThis, 'window', { configurable: true, value: network });
  t.after(() => {
    t.mock.timers.reset();
    if (previousWindow) Object.defineProperty(globalThis, 'window', previousWindow);
    else Reflect.deleteProperty(globalThis, 'window');
  });

  class FakeVodVideo extends EventTarget {
    currentTime = 0;
    duration = 30;
    playbackRate = 1;
    muted = false;
    playsInline = false;
    paused = true;
    ended = false;
    readyState = 2;
    src = '';
    error: MediaError | null = null;
    bufferedRanges: Array<[number, number]> = [];
    buffered = {
      get length() { return this.owner.bufferedRanges.length; },
      start: (i: number) => this.bufferedRanges[i][0],
      end: (i: number) => this.bufferedRanges[i][1],
      owner: null as unknown as FakeVodVideo,
    };
    playImpl: () => Promise<void> = async () => { this.paused = false; };
    constructor() {
      super();
      this.buffered.owner = this;
    }
    load() {}
    pause() { this.paused = true; }
    play() { return this.playImpl(); }
    removeAttribute() { this.src = ''; }
  }

  // 1. NotAllowedError notifies onPlayBlocked instead of staying in fake playing state
  const blockedVideo = new FakeVodVideo();
  blockedVideo.playImpl = async () => {
    throw Object.assign(new Error('gesture required'), { name: 'NotAllowedError' });
  };
  let blockedCalls = 0;
  const blockedHandle = attachNvrVideoPlayer({
    video: blockedVideo as unknown as HTMLVideoElement,
    kind: 'mp4',
    sourceUrl: '/clip.mp4',
    isLive: false,
    autoPlay: true,
    shouldResume: () => true,
    muted: false,
    onPlayBlocked: () => { blockedCalls += 1; },
  });
  await new Promise<void>((r) => setImmediate(r));
  assert.equal(blockedCalls, 1);
  blockedHandle.destroy();

  // 2. AbortError retries automatically and unexpected pauses sync back after brief auto-resume guard
  const retryVideo = new FakeVodVideo();
  let playAttempts = 0;
  retryVideo.playImpl = async () => {
    playAttempts += 1;
    if (playAttempts === 1) throw Object.assign(new Error('interrupted'), { name: 'AbortError' });
    retryVideo.paused = false;
  };
  let unexpectedPauses = 0;
  const retryHandle = attachNvrVideoPlayer({
    video: retryVideo as unknown as HTMLVideoElement,
    kind: 'mp4',
    sourceUrl: '/clip.mp4',
    isLive: false,
    autoPlay: true,
    shouldResume: () => true,
    muted: false,
    onUnexpectedPause: () => { unexpectedPauses += 1; },
  });
  await new Promise<void>((r) => setImmediate(r));
  assert.equal(playAttempts, 1);
  t.mock.timers.tick(150);
  await new Promise<void>((r) => setImmediate(r));
  assert.equal(playAttempts, 2);
  assert.equal(retryVideo.paused, false);
  retryVideo.dispatchEvent(new Event('playing'));

  // External pause #1 auto-resumes after 180ms; external pause #2 within 2s reports unexpected pause
  retryVideo.pause();
  retryVideo.dispatchEvent(new Event('pause'));
  t.mock.timers.tick(180);
  await new Promise<void>((r) => setImmediate(r));
  assert.equal(playAttempts, 3);
  assert.equal(unexpectedPauses, 0);

  retryVideo.pause();
  retryVideo.dispatchEvent(new Event('pause'));
  t.mock.timers.tick(180);
  await new Promise<void>((r) => setImmediate(r));
  assert.equal(unexpectedPauses, 1);
  retryHandle.destroy();

  // 3. VOD watchdog jumps small buffered holes, recovers status to playing, and ends stuck tails
  const wdVideo = new FakeVodVideo();
  wdVideo.paused = false;
  wdVideo.currentTime = 10;
  wdVideo.bufferedRanges = [[10.5, 15]];
  const statuses: NvrVideoPlayerStatus[] = [];
  let endedCalls = 0;
  const wdHandle = attachNvrVideoPlayer({
    video: wdVideo as unknown as HTMLVideoElement,
    kind: 'mp4',
    sourceUrl: '/clip.mp4',
    isLive: false,
    autoPlay: true,
    shouldResume: () => true,
    muted: false,
    onStatusChange: (s) => statuses.push(s),
    onEnded: () => { endedCalls += 1; },
  });
  await new Promise<void>((r) => setImmediate(r));
  wdVideo.dispatchEvent(new Event('playing'));
  t.mock.timers.tick(2000);
  assert.equal(statuses.at(-1), 'buffering');
  t.mock.timers.tick(1000);
  await new Promise<void>((r) => setImmediate(r));
  assert.ok(Math.abs(wdVideo.currentTime - 10.55) < 0.001);
  wdVideo.currentTime = 11.2;
  t.mock.timers.tick(1000);
  assert.equal(statuses.at(-1), 'playing');

  wdVideo.currentTime = 29.6;
  t.mock.timers.tick(4000);
  assert.equal(endedCalls, 1);
  wdHandle.destroy();
});


test('applyOnvifResolveToDraft prefills main/sub RTSP URLs, credentials, and suggested name', () => {
  const emptyDraft: NvrCameraDraft = {
    name: '',
    mainUrl: '',
    mainUrlDirty: true,
    mainUsername: '',
    mainPassword: '',
    subUrl: '',
    subUrlDirty: false,
    subCleared: false,
    subUsername: '',
    subPassword: '',
    enabled: true,
    recordingEnabled: true,
    audioEnabled: true,
  };
  const resolved = {
    device: {
      ip: '192.168.31.126',
      port: 8000,
      xaddr: 'http://192.168.31.126:8000/onvif/device_service',
      manufacturer: 'TP-LINK',
      model: 'IPC44AW',
      firmwareVersion: '1.0',
      serialNumber: 'SN1',
      suggestedName: 'TP-LINK IPC44AW',
    },
    mainUrl: 'rtsp://192.168.31.126:554/stream1',
    subUrl: 'rtsp://192.168.31.126:554/stream2',
    profiles: [],
  };
  const next = applyOnvifResolveToDraft(emptyDraft, resolved, { username: ' admin ', password: 'secret' });
  assert.equal(next.name, 'TP-LINK IPC44AW');
  assert.equal(next.mainUrl, 'rtsp://192.168.31.126:554/stream1');
  assert.equal(next.subUrl, 'rtsp://192.168.31.126:554/stream2');
  assert.equal(next.mainUsername, 'admin');
  assert.equal(next.mainPassword, 'secret');
  assert.equal(next.subUsername, 'admin');
  assert.equal(next.subPassword, 'secret');
  assert.equal(next.subCleared, false);

  const probeBody = buildProbeCameraRequestBody(next, null);
  assert.equal(probeBody.mainUrl, 'rtsp://192.168.31.126:554/stream1');
  assert.equal(probeBody.subUrl, 'rtsp://192.168.31.126:554/stream2');
  const saveBody = buildSaveCameraRequestBody(next, null);
  assert.equal(saveBody.name, 'TP-LINK IPC44AW');
  assert.equal(saveBody.mainUsername, 'admin');
  assert.equal(saveBody.mainPassword, 'secret');
});

test('resolveBatchDeviceCredentials prefers per-device overrides and falls back to shared credentials', () => {
  const shared = { username: ' admin ', password: 'shared-pass' };
  const overrides = {
    'cam-b': { username: ' operator ', password: 'custom-pass' },
  };
  assert.deepEqual(resolveBatchDeviceCredentials('cam-a', shared, overrides), {
    username: 'admin',
    password: 'shared-pass',
  });
  assert.deepEqual(resolveBatchDeviceCredentials('cam-b', shared, overrides), {
    username: 'operator',
    password: 'custom-pass',
  });
});

test('batch partial failure preserves saved outcomes, removes succeeded items, and retries only failed items', () => {
  const devices = [
    {
      id: 'dev-a',
      ip: '192.168.31.125',
      port: 80,
      xaddr: 'http://192.168.31.125/onvif/device_service',
      name: 'Cam A',
      manufacturer: 'BrandA',
      model: 'ModelA',
      hardware: 'ModelA',
      source: 'ws-discovery',
      alreadyAdded: false,
      existingCameraId: null,
      existingCameraName: null,
    },
    {
      id: 'dev-b',
      ip: '192.168.31.126',
      port: 8000,
      xaddr: 'http://192.168.31.126:8000/onvif/device_service',
      name: 'Cam B',
      manufacturer: 'BrandB',
      model: 'ModelB',
      hardware: 'ModelB',
      source: 'ws-discovery',
      alreadyAdded: false,
      existingCameraId: null,
      existingCameraName: null,
    },
  ];

  // Attempt 1: both A and B are selected.
  let selectedIds = ['dev-a', 'dev-b'];
  let outcomes = mergePendingBatchOutcomes({}, selectPendingBatchDevices(devices, selectedIds, {}));
  assert.equal(outcomes['dev-a']?.status, 'pending');
  assert.equal(outcomes['dev-b']?.status, 'pending');

  // A succeeds -> removed from selectedIds, outcome preserved.
  const afterA = applyBatchDeviceOutcome(selectedIds, outcomes, 'dev-a', {
    status: 'saved',
    message: '已添加为「Cam A」',
  });
  selectedIds = afterA.selectedIds;
  outcomes = afterA.outcomes;

  // B fails -> stays in selectedIds with error outcome.
  const afterB = applyBatchDeviceOutcome(selectedIds, outcomes, 'dev-b', {
    status: 'error',
    message: '认证失败',
  });
  selectedIds = afterB.selectedIds;
  outcomes = afterB.outcomes;

  assert.deepEqual(selectedIds, ['dev-b']);
  assert.equal(outcomes['dev-a']?.status, 'saved');
  assert.equal(outcomes['dev-b']?.status, 'error');

  // Attempt 2 (retry): pending set contains ONLY B, and merging pending preserves A's saved outcome.
  const retryTargets = selectPendingBatchDevices(devices, selectedIds, outcomes);
  assert.deepEqual(retryTargets.map((d) => d.id), ['dev-b']);
  const retryOutcomes = mergePendingBatchOutcomes(outcomes, retryTargets);
  assert.equal(retryOutcomes['dev-a']?.status, 'saved');
  assert.equal(retryOutcomes['dev-a']?.message, '已添加为「Cam A」');
  assert.equal(retryOutcomes['dev-b']?.status, 'pending');

  // Even if dev-a were still in selectedIds, selectPendingBatchDevices excludes saved items.
  assert.deepEqual(
    selectPendingBatchDevices(devices, ['dev-a', 'dev-b'], outcomes).map((d) => d.id),
    ['dev-b'],
  );

  // Action resolution after A succeeded and B failed:
  const devC = {
    id: 'dev-c',
    ip: '192.168.31.127',
    port: 80,
    xaddr: 'http://192.168.31.127/onvif/device_service',
    name: 'Cam C',
    manufacturer: 'BrandC',
    model: 'ModelC',
    hardware: 'ModelC',
    source: 'ws-discovery',
    alreadyAdded: false,
    existingCameraId: null,
    existingCameraName: null,
  };
  const allDevices = [...devices, devC];

  // 1) Only failed B selected -> retry-only batch action (1 device).
  assert.deepEqual(
    resolveOnvifSelectionAction(selectPendingBatchDevices(allDevices, ['dev-b'], outcomes), outcomes),
    { mode: 'batch', isRetryOnly: true, count: 1 },
  );

  // 2) Uncheck B and select untried C -> single-device resolve/prefill flow, not retry.
  assert.deepEqual(
    resolveOnvifSelectionAction(selectPendingBatchDevices(allDevices, ['dev-c'], outcomes), outcomes),
    { mode: 'single', isRetryOnly: false, count: 1 },
  );

  // 3) Mixed selection (failed B + untried C) -> normal batch add (not retry-only).
  assert.deepEqual(
    resolveOnvifSelectionAction(selectPendingBatchDevices(allDevices, ['dev-b', 'dev-c'], outcomes), outcomes),
    { mode: 'batch', isRetryOnly: false, count: 2 },
  );

  // 4) Multiple failed devices selected -> retry-only batch action.
  const bothFailedOutcomes = {
    ...outcomes,
    'dev-c': { status: 'error' as const, message: '超时' },
  };
  assert.deepEqual(
    resolveOnvifSelectionAction(
      selectPendingBatchDevices(allDevices, ['dev-b', 'dev-c'], bothFailedOutcomes),
      bothFailedOutcomes,
    ),
    { mode: 'batch', isRetryOnly: true, count: 2 },
  );

  // 5) In-flight retry of single failed B (status transitioned to pending) keeps batch mode.
  assert.deepEqual(
    resolveOnvifSelectionAction(retryTargets, retryOutcomes, 'batch'),
    { mode: 'batch', isRetryOnly: false, count: 1 },
  );
});

test('buildSaveCameraRequestBody serializes per-camera retentionDays override and blank reset', () => {
  const baseDraft = {
    name: '客厅',
    mainUrl: 'rtsp://192.168.31.120:554/stream1',
    mainUrlDirty: true,
    mainUsername: '',
    mainPassword: '',
    subUrl: '',
    subUrlDirty: false,
    subCleared: false,
    subUsername: '',
    subPassword: '',
    enabled: true,
    recordingEnabled: true,
    audioEnabled: true,
  };
  const withOverride = buildSaveCameraRequestBody({ ...baseDraft, retentionDays: '14' }, null);
  assert.equal(withOverride.retentionDays, 14);

  const cleared = buildSaveCameraRequestBody({ ...baseDraft, retentionDays: '' }, null);
  assert.equal(cleared.retentionDays, null);
});

test('findAdjacentMotionEvent steps to previous and next motion events with boundary checks', async () => {
  const { findAdjacentMotionEvent } = await import('../workbenches/nvr/nvrTimelineWindow');
  const events: Array<[number, number]> = [
    [100_000, 120_000],
    [200_000, 230_000],
    [300_000, 315_000],
  ];
  assert.equal(findAdjacentMotionEvent([], 150_000, 'next'), null);
  assert.equal(findAdjacentMotionEvent(events, 50_000, 'prev'), null);
  assert.equal(findAdjacentMotionEvent(events, 50_000, 'next'), 100_000);
  assert.equal(findAdjacentMotionEvent(events, 100_000, 'next'), 200_000);
  assert.equal(findAdjacentMotionEvent(events, 200_000, 'prev'), 100_000);
  assert.equal(findAdjacentMotionEvent(events, 200_000, 'next'), 300_000);
  assert.equal(findAdjacentMotionEvent(events, 300_000, 'next'), null);
  assert.equal(findAdjacentMotionEvent(events, 350_000, 'prev'), 300_000);
});
