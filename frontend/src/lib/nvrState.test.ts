import test from 'node:test';
import assert from 'node:assert/strict';
import {
  NVR_LIVE_QUALITY_STORAGE_KEY,
  applyBatchDeviceOutcome,
  applyLiveAudioModeSelection,
  applyLiveTransportModeSelection,
  applyOnvifResolveToDraft,
  buildNvrPageNumbers,
  buildNvrWebSocketUrl,
  buildProbeCameraRequestBody,
  buildSaveCameraRequestBody,
  mergePendingBatchOutcomes,
  resolveBatchDeviceCredentials,
  resolveOnvifSelectionAction,
  selectPendingBatchDevices,
  formatClockTime,
  paginateEnabledNvrGridCameras,
  recordingDayStartMs,
  recordingLocalTimeToIso,
  playbackSecondsToWallTime,
  wallTimeToPlaybackSeconds,
  readStoredNvrLiveQuality,
  resolveLiveSettingsHints,
  resolveLiveStreamPlan,
  resolveNvrMediaUrl,
  resolveRtspEditPasswordPolicy,
  selectVisibleNvrPageItems,
  writeStoredNvrLiveQuality,
  type NvrCameraDraft,
  type NvrCameraItem,
} from './nvrState';
import {
  computeRotatedTrackFraction,
  detectTouchMobileDevice,
  isIosGravityInverted,
  isPortraitViewport,
  resolveGravityLandscapeDirection,
} from './nvrFullscreenOrientation';
import {
  WS_AUDIO_CODEC_ALAW,
  WS_AUDIO_CODEC_ULAW,
  decodeAlawToFloat32,
  decodeUlawToFloat32,
  parseNvrWsAudioFrame,
} from './nvrAudioDecoder';
import {
  dispatchNvrPreparedDownload,
  extractWebdavAliasRoot,
  joinAliasRootAndFileServicePath,
  type NvrFlutterInAppWebViewLike,
  type NvrWindowBridgeEnv,
} from './nvrDownloadBridge';
import { NvrMediaSessionManager, attachNvrVideoPlayer, buildFlvMediaDataSource, nvrVodBufferPolicy, type NvrVideoPlayerStatus } from './nvrPlayer';
import { prepareNvrRange, preparationPollDelayMs } from './nvrPreparation';
import { computePlaybackWindowSeconds, exclusiveEndMs, loadPlaybackClip, playbackLeadSeconds, recentPlaybackBounds, seekInPlaybackClip } from './nvrContinuousPlayback';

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

test('resolveNvrMediaUrl and buildNvrWebSocketUrl handle LAN, Market, Projection, assetBase and reject unsafe paths', () => {
  assert.equal(
    resolveNvrMediaUrl({ basePath: '/apps/nvr' }, 'live/cam-1/hls/index.m3u8?quality=main'),
    '/apps/nvr/media/live/cam-1/hls/index.m3u8?quality=main',
  );
  assert.equal(
    resolveNvrMediaUrl(
      { basePath: '/plugin/10001/pluginhub/apps/nvr', assetBase: 'https://192.168.31.10:18443/plugin/10001/pluginhub/' },
      'media/recordings/rec-1/file?download=0',
      '/plugin/10001/pluginhub/apps/nvr/media/',
    ),
    'https://192.168.31.10:18443/plugin/10001/pluginhub/apps/nvr/media/recordings/rec-1/file?download=0',
  );
  assert.equal(
    buildNvrWebSocketUrl(
      { basePath: '/plugin/10001/xmhubnvr' },
      'live/cam-1/ws?quality=main&audio_only=1',
      '/plugin/10001/xmhubnvr/media/',
      'https://192.168.31.10:18443/plugin/10001/xmhubnvr/',
    ),
    'wss://192.168.31.10:18443/plugin/10001/xmhubnvr/media/live/cam-1/ws?quality=main&audio_only=1',
  );

  // Reject path traversal & scheme smuggling
  assert.equal(resolveNvrMediaUrl({ basePath: '/apps/nvr' }, '../../etc/passwd'), '');
  assert.equal(resolveNvrMediaUrl({ basePath: '/apps/nvr' }, 'https://evil.example/a.m3u8'), '');
  assert.equal(resolveNvrMediaUrl({ basePath: '/apps/nvr' }, '//evil.example/a.m3u8'), '');
  assert.equal(buildNvrWebSocketUrl({ basePath: '/apps/nvr' }, 'live\\bad'), '');
});

test('resolveLiveStreamPlan chooses quality, HEVC fallback, and audio transport across devices', () => {
  const hevcCam = makeCamera(); // main=hevc+pcm_alaw, sub=h264+pcm_alaw

  // Mobile defaults to muted sub stream
  const mobilePlan = resolveLiveStreamPlan({
    camera: hevcCam,
    qualityPref: 'auto',
    hostChannel: 'mobile_app_webview',
    viewportWidth: 390,
    canPlayHevc: true,
    audioWanted: false,
    preferredAudioMode: 'hls_aac',
    preferredTransport: 'hls',
    hasFfmpeg: true,
  });
  assert.equal(mobilePlan.effectiveQuality, 'sub');
  assert.equal(mobilePlan.audioChannel, 'none');
  assert.equal(mobilePlan.videoMediaPath, 'live/cam-entrance/hls/index.m3u8?quality=sub&audio=none');

  // Desktop defaults to main, falls back to sub when HEVC is unsupported cleanly
  const hevcFallback = resolveLiveStreamPlan({
    camera: hevcCam,
    qualityPref: 'auto',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: false,
    audioWanted: true,
    preferredAudioMode: 'hls_aac',
    preferredTransport: 'flv',
    hasFfmpeg: true,
  });
  assert.equal(hevcFallback.effectiveQuality, 'sub');
  assert.equal(hevcFallback.hevcFallbackToSub, true);
  assert.equal(hevcFallback.transport, 'hls'); // unmuted hls_aac forces HLS
  assert.equal(hevcFallback.audioChannel, 'hls_aac');
  assert.match(hevcFallback.fallbackNotice || '', /HEVC/);

  // WS audio subscribes quality=main even while watching H.264 sub video, and FLV works on H.264 sub
  const wsSubPlan = resolveLiveStreamPlan({
    camera: hevcCam,
    qualityPref: 'sub',
    hostChannel: 'desktop_micro_app',
    viewportWidth: 1280,
    canPlayHevc: false,
    audioWanted: true,
    preferredAudioMode: 'ws_audio',
    preferredTransport: 'flv',
    hasFfmpeg: true,
  });
  assert.equal(wsSubPlan.effectiveQuality, 'sub');
  assert.equal(wsSubPlan.transport, 'flv');
  assert.equal(wsSubPlan.videoMediaPath, 'live/cam-entrance/flv?quality=sub');
  assert.equal(wsSubPlan.audioChannel, 'ws_audio');
  assert.equal(wsSubPlan.audioWsMediaPath, 'live/cam-entrance/ws?quality=main&audio_only=1');

  // Sub stream missing audio falls back to main WS audio even if preferred mode is hls_aac
  const subNoAudioCam = makeCamera({
    probed: {
      ...hevcCam.probed!,
      sub: { ...hevcCam.probed!.sub, audioCodec: null, audioSampleRate: null, audioChannels: null },
    },
  });
  const subFallbackAudio = resolveLiveStreamPlan({
    camera: subNoAudioCam,
    qualityPref: 'sub',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: true,
    preferredAudioMode: 'hls_aac',
    preferredTransport: 'hls',
    hasFfmpeg: true,
  });
  assert.equal(subFallbackAudio.audioChannel, 'ws_audio');
  assert.equal(subFallbackAudio.audioWsMediaPath, 'live/cam-entrance/ws?quality=main&audio_only=1');

  // HEVC disables FLV; audioEnabled=false suppresses audio channels
  const hevcNoFlv = resolveLiveStreamPlan({
    camera: makeCamera({ audioEnabled: false }),
    qualityPref: 'main',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: true,
    preferredAudioMode: 'hls_aac',
    preferredTransport: 'flv',
    hasFfmpeg: true,
  });
  assert.equal(hevcNoFlv.canUseFlv, false);
  assert.equal(hevcNoFlv.transport, 'hls');
  assert.equal(hevcNoFlv.audioChannel, 'none');
});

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

test('G.711 decoders and MiBeeNvr WebSocket frame parser decode binary wire frames', () => {
  const alawOut = decodeAlawToFloat32(new Uint8Array([0x00, 0x55, 0xaa, 0xff]));
  const ulawOut = decodeUlawToFloat32(new Uint8Array([0x00, 0x7f, 0xff]));
  assert.equal(alawOut.length, 4);
  assert.equal(ulawOut.length, 3);
  for (const sample of [...alawOut, ...ulawOut]) {
    assert.ok(Number.isFinite(sample) && sample >= -1 && sample <= 1);
  }

  // 0x05 AudioCodecInfo
  const codecBuf = new ArrayBuffer(7);
  const cv = new DataView(codecBuf);
  cv.setUint8(0, 0x05);
  cv.setUint8(1, WS_AUDIO_CODEC_ALAW);
  cv.setUint32(2, 8000, false);
  cv.setUint8(6, 1);
  const parsedCodec = parseNvrWsAudioFrame(codecBuf);
  assert.deepEqual(parsedCodec?.kind, 'codec_info');
  if (parsedCodec?.kind === 'codec_info') {
    assert.equal(parsedCodec.codecId, WS_AUDIO_CODEC_ALAW);
    assert.equal(parsedCodec.sampleRate, 8000);
    assert.equal(parsedCodec.channels, 1);
  }

  // 0x03 AudioFrame
  const frameBuf = new ArrayBuffer(14 + 3);
  const fv = new DataView(frameBuf);
  fv.setUint8(0, 0x03);
  fv.setUint32(1, 0, false);
  fv.setUint32(5, 90000, false);
  fv.setUint8(9, WS_AUDIO_CODEC_ULAW);
  fv.setUint32(10, 3, false);
  new Uint8Array(frameBuf, 14).set([0x10, 0x20, 0x30]);
  const parsedFrame = parseNvrWsAudioFrame(frameBuf);
  assert.equal(parsedFrame?.kind, 'audio_frame');
  if (parsedFrame?.kind === 'audio_frame') {
    assert.equal(parsedFrame.pts90k, 90000);
    assert.equal(parsedFrame.codecId, WS_AUDIO_CODEC_ULAW);
    assert.deepEqual([...parsedFrame.payload], [0x10, 0x20, 0x30]);
  }

  // Truncated audio frame & codec frame & EOS
  const truncAudio = new Uint8Array([0x03, 0, 0, 0, 0, 0, 0, 0, 0, 1]).buffer;
  const truncCodec = new Uint8Array([0x05, 0x02, 0, 0]).buffer;
  assert.equal(parseNvrWsAudioFrame(truncAudio), null);
  assert.equal(parseNvrWsAudioFrame(truncCodec), null);
  assert.deepEqual(parseNvrWsAudioFrame(new Uint8Array([0xff]).buffer), { kind: 'eos' });
});

test('nvrDownloadBridge dispatches Android, Windows micro-app, and LAN browser downloads cleanly', async () => {
  const prepared = {
    fileServicePath: '/pool0/data/CameraRecordings/cam-1/clip.mp4',
    filename: 'clip.mp4',
    size: 4096,
    mtime: 1732900000,
    mimeType: 'video/mp4',
    browserDownloadUrl: 'media/recordings/rec-1/file?download=1&mode=compat_aac',
  };

  // Android WebView bridge
  const androidCalls: Array<{ name: string; data: Record<string, unknown> }> = [];
  const androidEnv = {
    hs_callHandler(name: string, data: Record<string, unknown>, cb?: (res: unknown) => void) {
      androidCalls.push({ name, data });
      cb?.({ code: 0 });
    },
  };
  const androidRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/10001/pluginhub/apps/nvr' },
    win: androidEnv,
  });
  assert.equal(androidRes.ok, true);
  assert.equal(androidRes.state, 'acknowledged');
  assert.equal(androidRes.dispatchedVia, 'android_normal_download');
  assert.equal(androidRes.fallbackBrowserUrl, null);
  assert.deepEqual(androidCalls, [{ name: 'normal_download', data: { pathList: [prepared.fileServicePath] } }]);

  // Windows micro-app bridge
  assert.equal(extractWebdavAliasRoot({ data: { webDAV: { alias_root: '/dav/sata0' } } }), '/dav/sata0');
  assert.equal(
    joinAliasRootAndFileServicePath('/dav/sata0/', '/pool0/data/CameraRecordings/cam-1/clip.mp4'),
    '/dav/sata0/pool0/data/CameraRecordings/cam-1/clip.mp4',
  );
  const dispatched: Array<Record<string, unknown>> = [];
  const winEnv = {
    __MICRO_APP_ENVIRONMENT__: true,
    __MICRO_APP_NAME__: 'pluginhub',
    microApp: {
      dispatch(payload: Record<string, unknown>) {
        dispatched.push(payload);
      },
    },
  };
  const winRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/10001/pluginhub/apps/nvr', assetBase: 'http://192.168.31.10/plugin/10001/pluginhub/' },
    win: winEnv,
    fetchImpl: async (url, init) => {
      assert.equal(url, 'http://192.168.31.10/cgi-bin/luci/filemgr/get_pool_info');
      assert.equal(init?.method, 'POST');
      assert.equal(init?.credentials, 'include');
      assert.equal(new Headers(init?.headers).get('Content-Type'), 'application/json');
      assert.equal(init?.body, '{}');
      return new Response(JSON.stringify({ data: { webDAV: { alias_root: '/dav/sata0' } } }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    },
  });
  assert.equal(winRes.ok, true);
  assert.equal(winRes.state, 'called');
  assert.equal(winRes.dispatchedVia, 'windows_micro_app');
  assert.equal(winRes.fallbackBrowserUrl, null);
  assert.deepEqual(dispatched, [{ params: { cmd: 'download', spath: [{
    name: prepared.filename, size: prepared.size, mtime: prepared.mtime,
    sPath: '/dav/sata0/pool0/data/CameraRecordings/cam-1/clip.mp4',
  }] } }]);

  // LAN browser streaming <a download>
  let clickedHref = '';
  let clickedDownload = '';
  const fakeAnchor = {
    href: '',
    download: '',
    rel: '',
    style: { display: '' },
    click() {
      clickedHref = this.href;
      clickedDownload = this.download;
    },
    remove() {},
  };
  const fakeDoc = {
    createElement: () => fakeAnchor,
    body: { appendChild: () => {} },
  } as unknown as Document;
  const lanRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/apps/nvr' },
    win: {
      document: fakeDoc,
      parent: new Proxy({}, { get() { throw new DOMException('Cross-origin frame', 'SecurityError'); } }),
    },
  });
  assert.equal(lanRes.ok, true);
  assert.equal(lanRes.dispatchedVia, 'browser_http');
  assert.equal(clickedHref, '/apps/nvr/media/recordings/rec-1/file?download=1&mode=compat_aac');
  assert.equal(clickedDownload, 'clip.mp4');
});

test('NvrMediaSessionManager caches, deduplicates, and renews 60s before expiry', async () => {
  let currentNowMs = 1_000_000;
  let calls = 0;
  const mgr = new NvrMediaSessionManager({
    refreshLeadMs: 60_000,
    nowMs: () => currentNowMs,
    requestSession: async () => {
      calls += 1;
      const expSec = 601; // NAS clock is unrelated to the client monotonic clock.
      return {
        ok: true,
        data: { expiresAt: expSec, ttlSec: 600, mediaBasePath: '/apps/nvr/media/' },
        error: null,
      };
    },
  });

  const ctx = {
    pluginId: 'nvr' as const,
    basePath: '/apps/nvr',
    marketPath: '/',
    sessionToken: 's',
    csrfToken: 'c',
    sessionHeaderName: 'X-Nvr-Session',
  };

  // Deduplicates concurrent calls
  const [a, b] = await Promise.all([mgr.ensureSession(ctx), mgr.ensureSession(ctx)]);
  assert.equal(a.ok && b.ok, true);
  assert.equal(calls, 1);

  // Within valid window (>60s left) -> cached
  currentNowMs += 500_000;
  await mgr.ensureSession(ctx);
  assert.equal(calls, 1);

  // Within 60s of expiry -> renews
  currentNowMs += 50_000;
  await mgr.ensureSession(ctx);
  assert.equal(calls, 2);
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

test('Android callback timeout reports an unconfirmed call without dispatching a second download', async () => {
  let calls = 0;
  const result = await dispatchNvrPreparedDownload({
    prepared: { fileServicePath: '/pool0/data/CameraRecordings/clip.mp4', filename: 'clip.mp4', size: 100,
      mtime: 1, mimeType: 'video/mp4', browserDownloadUrl: 'media/recordings/clip/file?download=1' },
    ctx: { basePath: '/apps/nvr' },
    win: { hs_callHandler() { calls += 1; } },
  });
  assert.equal(calls, 1);
  assert.equal(result.state, 'called');
  assert.equal(result.dispatchedVia, 'android_normal_download');
  assert.equal(result.fallbackBrowserUrl, null);
  assert.match(result.message, /尚未收到确认/);
  assert.doesNotMatch(result.message, /下载成功|已提交至/);
});

test('media sessions cannot carry a stale grant across a changed host or parent session', async () => {
  const resolvers: Array<(value: { ok: boolean; data: { expiresAt: number; ttlSec: number; mediaBasePath: string }; error: null }) => void> = [];
  const mgr = new NvrMediaSessionManager({ nowMs: () => 1000,
    requestSession: async () => new Promise((resolve) => resolvers.push(resolve)),
  });
  const ctx = { pluginId: 'nvr' as const, basePath: '/apps/nvr', marketPath: '/', sessionToken: 'old',
    csrfToken: 'c', sessionHeaderName: 'X-Nvr-Session', assetBase: 'https://first.example/' };
  const old = mgr.ensureSession(ctx);
  const next = mgr.ensureSession({ ...ctx, sessionToken: 'new', assetBase: 'https://second.example/' });
  resolvers[0]({ ok: true, data: { expiresAt: 601, ttlSec: 600, mediaBasePath: '/old/' }, error: null });
  assert.equal((await old).ok, false);
  resolvers[1]({ ok: true, data: { expiresAt: 601, ttlSec: 600, mediaBasePath: '/new/' }, error: null });
  assert.equal((await next).ok, true);
  assert.equal(mgr.currentSession?.mediaBasePath, '/new/');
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

test('Android Flutter/WebView download bridges handle parent iframe chaining, _callHandler, JSON errors, and block unsafe browser fallback', async () => {
  const prepared = {
    fileServicePath: '/pool0/data/CameraRecordings/cam-1/clip.mp4',
    filename: 'clip.mp4',
    size: 4096,
    mtime: 1732900000,
    mimeType: 'video/mp4',
    browserDownloadUrl: 'media/recordings/rec-1/file?download=1&mode=original',
  };

  // 1. flutter_inappwebview.callHandler hosted on parent WebView window (iframe market case)
  const unrelatedCallbacks: Array<{ response: unknown; requestId: unknown }> = [];
  const flutterCalls: Array<unknown[]> = [];
  const parentWin: NvrWindowBridgeEnv = {
    hs_appCallBackToWeb(response, requestId) {
      unrelatedCallbacks.push({ response, requestId });
    },
    flutter_inappwebview: {
      callHandler(name: string, ...args: unknown[]) {
        flutterCalls.push([name, ...args]);
        const reqId = String(args[2] ?? '');
        queueMicrotask(() => {
          if (flutterCalls.length === 1) {
            parentWin.hs_appCallBackToWeb?.('{"code":0}', reqId);
          } else if (flutterCalls.length === 2) {
            parentWin.hs_appCallBackToWeb?.('{"code":-1,"msg":"denied"}', reqId);
          }
        });
        return flutterCalls.length === 3 ? -1 : 0;
      },
    },
  };
  const childWin: NvrWindowBridgeEnv = { parent: parentWin };

  const okRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/u10001/pluginhub/apps/nvr' },
    win: childWin,
  });
  assert.equal(okRes.ok, true);
  assert.equal(okRes.state, 'acknowledged');
  assert.equal(okRes.dispatchedVia, 'android_normal_download');
  assert.equal(okRes.fallbackBrowserUrl, null);
  assert.deepEqual(flutterCalls[0], [
    'hs_webCallAppHandler',
    'normal_download',
    { pathList: [prepared.fileServicePath] },
    '1',
  ]);

  // Chained callback still forwards unrelated request IDs to the prior handler.
  parentWin.hs_appCallBackToWeb?.({ code: 0 }, 'other-99');
  assert.deepEqual(unrelatedCallbacks, [{ response: { code: 0 }, requestId: 'other-99' }]);

  const jsonErrRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/u10001/pluginhub/apps/nvr' },
    win: childWin,
  });
  assert.equal(jsonErrRes.ok, false);
  assert.equal(jsonErrRes.state, 'failed');
  assert.equal(jsonErrRes.dispatchedVia, 'none');
  assert.equal(jsonErrRes.fallbackBrowserUrl, null);

  const rejectStartMs = Date.now();
  const rejectRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/u10001/pluginhub/apps/nvr' },
    win: childWin,
  });
  assert.equal(rejectRes.ok, false);
  assert.equal(rejectRes.state, 'failed');
  assert.equal(rejectRes.fallbackBrowserUrl, null);
  assert.equal(Date.now() - rejectStartMs < 500, true);

  // 2. flutter_inappwebview._callHandler fallback cleans up temporary callback slots
  let rawSlotPresentDuringCall = false;
  let capturedRawCallId = -1;
  let capturedArgsJson = '';
  const rawBridge: NvrFlutterInAppWebViewLike = {
    _callHandler(handlerName: string, callHandlerId: number, argsJson: string) {
      assert.equal(handlerName, 'hs_webCallAppHandler');
      capturedRawCallId = callHandlerId;
      capturedArgsJson = argsJson;
      rawSlotPresentDuringCall = typeof rawBridge[callHandlerId] === 'function';
      queueMicrotask(() => {
        rawBridge[callHandlerId]?.(0);
        rawEnv.hs_appCallBackToWeb?.({ code: 0 }, '1');
      });
    },
  };
  const rawEnv: NvrWindowBridgeEnv = { flutter_inappwebview: rawBridge };
  const rawRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/u10001/xmhubnvr' },
    win: rawEnv,
  });
  assert.equal(rawSlotPresentDuringCall, true);
  assert.equal(Object.prototype.hasOwnProperty.call(rawBridge, capturedRawCallId), false);
  assert.deepEqual(JSON.parse(capturedArgsJson), ['normal_download', { pathList: [prepared.fileServicePath] }, '1']);
  assert.equal(rawRes.ok, true);
  assert.equal(rawRes.state, 'acknowledged');
  assert.equal(rawRes.fallbackBrowserUrl, null);

  // 3. android_webview legacy transport stringifies the payload argument
  const awCalls: Array<unknown[]> = [];
  const awEnv: NvrWindowBridgeEnv = {
    android_webview: {
      callHandler(name: string, ...args: unknown[]) {
        awCalls.push([name, ...args]);
        queueMicrotask(() => awEnv.hs_appCallBackToWeb?.({ code: 0 }, String(args[2] ?? '')));
        return 0;
      },
    },
  };
  const awRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/u10001/xmhubnvr' },
    win: awEnv,
  });
  assert.equal(awRes.ok, true);
  assert.equal(awRes.state, 'acknowledged');
  assert.deepEqual(awCalls[0], [
    'hs_webCallAppHandler',
    'normal_download',
    JSON.stringify({ pathList: [prepared.fileServicePath] }),
    '1',
  ]);

  // 4. Mobile App WebView without any native bridge blocks <a download> jump to external browser
  let anchorClicks = 0;
  const noBridgeDoc = {
    createElement: () => ({ href: '', download: '', rel: '', style: { display: '' }, click() { anchorClicks += 1; }, remove() {} }),
    body: { appendChild: () => {} },
  } as unknown as Document;
  for (const mobileEnv of [
    { location: { pathname: '/plugin/u10001/xmhubnvr/' }, document: noBridgeDoc },
    { navigator: { userAgent: 'Mozilla/5.0 (Linux; Android 14; wv) AppleWebKit/537.36 XiaomiSmartStorage' }, document: noBridgeDoc },
  ] satisfies NvrWindowBridgeEnv[]) {
    const blockedRes = await dispatchNvrPreparedDownload({
      prepared,
      ctx: { basePath: '/plugin/u10001/xmhubnvr' },
      win: mobileEnv,
    });
    assert.equal(blockedRes.ok, false);
    assert.equal(blockedRes.state, 'failed');
    assert.equal(blockedRes.platform, 'mobile_app_webview');
    assert.equal(blockedRes.dispatchedVia, 'none');
    assert.equal(blockedRes.fallbackBrowserUrl, null);
  }
  assert.equal(anchorClicks, 0);

  // 5. Desktop micro-app finds microApp.dispatch and __MICRO_APP_PUBLIC_PATH__ on proxyWindow
  const desktopDispatched: Array<Record<string, unknown>> = [];
  const desktopEnv: NvrWindowBridgeEnv = {
    __MICRO_APP_ENVIRONMENT__: true,
    proxyWindow: {
      __MICRO_APP_PUBLIC_PATH__: 'http://192.168.31.10/plugin/10001/pluginhub/',
      microApp: {
        dispatch(payload: Record<string, unknown>) {
          desktopDispatched.push(payload);
        },
      },
    },
  };
  const desktopRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/10001/pluginhub/apps/nvr' },
    win: desktopEnv,
    fetchImpl: async (url) => {
      assert.equal(url, 'http://192.168.31.10/cgi-bin/luci/filemgr/get_pool_info');
      return new Response(JSON.stringify({ data: { webDAV: { alias_root: '/dav/sata0' } } }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    },
  });
  assert.equal(desktopRes.ok, true);
  assert.equal(desktopRes.dispatchedVia, 'windows_micro_app');
  assert.equal(desktopRes.fallbackBrowserUrl, null);
  assert.equal(desktopDispatched.length, 1);

  // 6. Desktop micro-app hides direct HTTP fallback on pool-info/bridge failures and enforces App-only capabilities
  let blockedDesktopClicks = 0;
  const desktopDoc = {
    createElement: () => ({ href: '', download: '', rel: '', style: { display: '' }, click() { blockedDesktopClicks += 1; }, remove() {} }),
    body: { appendChild: () => {} },
  } as unknown as Document;

  const missingAliasRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/10001/pluginhub/apps/nvr' },
    capabilities: {
      downloadBridge: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    },
    win: { ...desktopEnv, document: desktopDoc },
    fetchImpl: async () => new Response(JSON.stringify({ data: {} }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }),
  });
  assert.equal(missingAliasRes.ok, false);
  assert.equal(missingAliasRes.platform, 'desktop_micro_app');
  assert.equal(missingAliasRes.dispatchedVia, 'none');
  assert.equal(missingAliasRes.fallbackBrowserUrl, null);

  const failedFetchRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/10001/pluginhub/apps/nvr' },
    capabilities: {
      downloadBridge: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    },
    win: { ...desktopEnv, document: desktopDoc },
    fetchImpl: async () => {
      throw new Error('network error');
    },
  });
  assert.equal(failedFetchRes.ok, false);
  assert.equal(failedFetchRes.platform, 'desktop_micro_app');
  assert.equal(failedFetchRes.dispatchedVia, 'none');
  assert.equal(failedFetchRes.fallbackBrowserUrl, null);

  const electronNoBridgeEnv: NvrWindowBridgeEnv = {
    navigator: { userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Electron/35.7.2 Chrome/134.0.0.0' },
    location: { protocol: 'file:', pathname: '/C:/plugin/10001/pluginhub/apps/nvr/' },
    document: desktopDoc,
  };
  const electronBlockedRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/10001/pluginhub/apps/nvr' },
    capabilities: {
      downloadBridge: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    },
    win: electronNoBridgeEnv,
  });
  assert.equal(electronBlockedRes.ok, false);
  assert.equal(electronBlockedRes.platform, 'desktop_micro_app');
  assert.equal(electronBlockedRes.dispatchedVia, 'none');
  assert.equal(electronBlockedRes.fallbackBrowserUrl, null);

  const appGatewayDeniedRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/apps/nvr' },
    capabilities: {
      downloadBridge: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    },
    win: { document: desktopDoc },
  });
  assert.equal(appGatewayDeniedRes.ok, false);
  assert.equal(appGatewayDeniedRes.dispatchedVia, 'none');
  assert.equal(appGatewayDeniedRes.fallbackBrowserUrl, null);
  assert.equal(blockedDesktopClicks, 0);

  // 7. Server-confirmed LAN panel session allows browser HTTP download even under /plugin/.../pluginhub prefix
  let lanPanelHref = '';
  const lanPanelDoc = {
    createElement: () => ({ href: '', download: '', rel: '', style: { display: '' }, click() { lanPanelHref = this.href; }, remove() {} }),
    body: { appendChild: () => {} },
  } as unknown as Document;
  const lanPanelRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/u10001/pluginhub/apps/nvr' },
    capabilities: {
      downloadBridge: { androidNormalDownload: false, windowsMicroApp: false, browserHttp: true },
    },
    win: { document: lanPanelDoc },
  });
  assert.equal(lanPanelRes.ok, true);
  assert.equal(lanPanelRes.platform, 'lan_browser');
  assert.equal(lanPanelRes.dispatchedVia, 'browser_http');
  assert.equal(lanPanelRes.fallbackBrowserUrl, '/plugin/u10001/pluginhub/apps/nvr/media/recordings/rec-1/file?download=1&mode=original');
  assert.equal(lanPanelHref, '/plugin/u10001/pluginhub/apps/nvr/media/recordings/rec-1/file?download=1&mode=original');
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

test('buildFlvMediaDataSource declares video-only live stream so FLVDemuxer does not wait on absent audio', () => {
  const url = '/apps/nvr/media/live/cam-entrance/flv?quality=main';
  assert.deepEqual(buildFlvMediaDataSource(url), {
    type: 'flv',
    isLive: true,
    hasAudio: false,
    hasVideo: true,
    url,
    withCredentials: true,
  });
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

test('live stream audio/transport selection auto-couples soft conflicts and surfaces hard limits', () => {
  const hevcCam = makeCamera(); // main=hevc+pcm_alaw, sub=h264+pcm_alaw

  // Muted H.264 sub with FFmpeg predicts hls_aac
  const mutedHls = resolveLiveStreamPlan({
    camera: hevcCam,
    qualityPref: 'sub',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: false,
    preferredAudioMode: 'hls_aac',
    preferredTransport: 'hls',
    hasFfmpeg: true,
  });
  assert.equal(mutedHls.canUseHlsAac, true);
  assert.equal(mutedHls.canUseWsAudio, true);
  assert.equal(mutedHls.effectiveAudioMode, 'hls_aac');
  assert.equal(mutedHls.hasAudioTrack, true);

  // Muted H.264 sub with preferredAudioMode=hls_aac and preferredTransport=flv stays consistent across mute/unmute
  const mutedHlsOverFlv = resolveLiveStreamPlan({
    camera: hevcCam,
    qualityPref: 'sub',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: false,
    preferredAudioMode: 'hls_aac',
    preferredTransport: 'flv',
    hasFfmpeg: true,
  });
  const unmutedHlsOverFlv = resolveLiveStreamPlan({
    camera: hevcCam,
    qualityPref: 'sub',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: true,
    preferredAudioMode: 'hls_aac',
    preferredTransport: 'flv',
    hasFfmpeg: true,
  });
  assert.equal(mutedHlsOverFlv.transport, 'hls');
  assert.equal(mutedHlsOverFlv.effectiveAudioMode, 'hls_aac');
  assert.equal(unmutedHlsOverFlv.transport, mutedHlsOverFlv.transport);
  assert.equal(unmutedHlsOverFlv.effectiveAudioMode, mutedHlsOverFlv.effectiveAudioMode);
  assert.equal(mutedHlsOverFlv.canSelectFlv, true);

  // Muted and unmuted H.264 sub on FLV + WS G.711 both stay on FLV + ws_audio
  const mutedFlv = resolveLiveStreamPlan({
    camera: hevcCam,
    qualityPref: 'sub',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: false,
    preferredAudioMode: 'ws_audio',
    preferredTransport: 'flv',
    hasFfmpeg: true,
  });
  const unmutedFlv = resolveLiveStreamPlan({
    camera: hevcCam,
    qualityPref: 'sub',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: true,
    preferredAudioMode: 'ws_audio',
    preferredTransport: 'flv',
    hasFfmpeg: true,
  });
  assert.equal(mutedFlv.transport, 'flv');
  assert.equal(mutedFlv.effectiveAudioMode, 'ws_audio');
  assert.equal(unmutedFlv.transport, 'flv');
  assert.equal(unmutedFlv.effectiveAudioMode, 'ws_audio');

  // Selecting FLV while hls_aac is active auto-switches audio to ws_audio (regardless of mute)
  assert.deepEqual(applyLiveTransportModeSelection('flv', 'hls_aac', mutedHls), {
    audioMode: 'ws_audio',
    transportMode: 'flv',
  });

  // Selecting hls_aac while FLV is active auto-switches transport back to hls
  assert.deepEqual(applyLiveAudioModeSelection('hls_aac', 'flv', mutedFlv), {
    audioMode: 'hls_aac',
    transportMode: 'hls',
  });

  // Hints explain auto-coupling when both options are capable
  const hlsHints = resolveLiveSettingsHints({ camera: hevcCam, plan: mutedHls, hasFfmpeg: true });
  assert.equal(hlsHints.audioHint, null);
  assert.match(hlsHints.transportHint || '', /WS G\.711/);

  const flvHints = resolveLiveSettingsHints({ camera: hevcCam, plan: mutedFlv, hasFfmpeg: true });
  assert.match(flvHints.audioHint || '', /HLS/);
  assert.equal(flvHints.transportHint, null);

  // HEVC main stream rejects FLV selection and surfaces codec hint
  const hevcMain = resolveLiveStreamPlan({
    camera: hevcCam,
    qualityPref: 'main',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: true,
    preferredAudioMode: 'hls_aac',
    preferredTransport: 'hls',
    hasFfmpeg: true,
  });
  assert.equal(hevcMain.canUseFlv, false);
  assert.equal(hevcMain.canSelectFlv, false);
  assert.equal(applyLiveTransportModeSelection('flv', 'hls_aac', hevcMain), null);
  assert.match(resolveLiveSettingsHints({ camera: hevcCam, plan: hevcMain, hasFfmpeg: true }).transportHint || '', /HEVC/);

  // Without FFmpeg, hls_aac is disabled and unmuting falls back to ws_audio
  const noFfmpegPlan = resolveLiveStreamPlan({
    camera: hevcCam,
    qualityPref: 'sub',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: true,
    preferredAudioMode: 'hls_aac',
    preferredTransport: 'hls',
    hasFfmpeg: false,
  });
  assert.equal(noFfmpegPlan.canUseHlsAac, false);
  assert.equal(noFfmpegPlan.canUseWsAudio, true);
  assert.equal(noFfmpegPlan.effectiveAudioMode, 'ws_audio');
  assert.equal(applyLiveAudioModeSelection('hls_aac', 'hls', noFfmpegPlan), null);
  assert.match(resolveLiveSettingsHints({ camera: hevcCam, plan: noFfmpegPlan, hasFfmpeg: false }).audioHint || '', /FFmpeg/);

  // Sub stream missing audio disables hls_aac while keeping ws_audio via main stream
  const subNoAudioCam = makeCamera({
    probed: {
      ...hevcCam.probed!,
      sub: { ...hevcCam.probed!.sub, audioCodec: null, audioSampleRate: null, audioChannels: null },
    },
  });
  const subNoAudioPlan = resolveLiveStreamPlan({
    camera: subNoAudioCam,
    qualityPref: 'sub',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: false,
    preferredAudioMode: 'hls_aac',
    preferredTransport: 'hls',
    hasFfmpeg: true,
  });
  assert.equal(subNoAudioPlan.canUseHlsAac, false);
  assert.equal(subNoAudioPlan.canUseWsAudio, true);
  assert.equal(subNoAudioPlan.effectiveAudioMode, 'ws_audio');
  assert.equal(applyLiveAudioModeSelection('hls_aac', 'hls', subNoAudioPlan), null);

  // Camera with audio disabled disables both audio modes, keeps FLV selectable, and normalizes hls_aac->ws_audio
  const audioOffCam = makeCamera({ audioEnabled: false });
  const audioOffPlan = resolveLiveStreamPlan({
    camera: audioOffCam,
    qualityPref: 'sub',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: true,
    preferredAudioMode: 'ws_audio',
    preferredTransport: 'flv',
    hasFfmpeg: true,
  });
  assert.equal(audioOffPlan.hasAudioTrack, false);
  assert.equal(audioOffPlan.canSelectFlv, true);
  assert.equal(audioOffPlan.effectiveAudioMode, null);
  assert.equal(applyLiveAudioModeSelection('ws_audio', 'hls', audioOffPlan), null);
  assert.deepEqual(applyLiveTransportModeSelection('flv', 'hls_aac', audioOffPlan), {
    audioMode: 'ws_audio',
    transportMode: 'flv',
  });
  assert.match(resolveLiveSettingsHints({ camera: audioOffCam, plan: audioOffPlan, hasFfmpeg: true }).audioHint || '', /未启用声音/);

  // Sub stream has audio, main stream lacks audio, with FFmpeg -> HLS+AAC only (FLV disabled with accurate hint)
  const subOnlyAudioCam = makeCamera({
    probed: {
      ...hevcCam.probed!,
      main: { ...hevcCam.probed!.main, audioCodec: null, audioSampleRate: null, audioChannels: null },
    },
  });
  const subOnlyFfmpegPlan = resolveLiveStreamPlan({
    camera: subOnlyAudioCam,
    qualityPref: 'sub',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: true,
    preferredAudioMode: 'hls_aac',
    preferredTransport: 'flv',
    hasFfmpeg: true,
  });
  assert.equal(subOnlyFfmpegPlan.canUseFlv, true);
  assert.equal(subOnlyFfmpegPlan.canSelectFlv, false);
  assert.equal(subOnlyFfmpegPlan.canUseHlsAac, true);
  assert.equal(subOnlyFfmpegPlan.canUseWsAudio, false);
  assert.equal(subOnlyFfmpegPlan.transport, 'hls');
  assert.equal(subOnlyFfmpegPlan.effectiveAudioMode, 'hls_aac');
  assert.equal(applyLiveTransportModeSelection('flv', 'hls_aac', subOnlyFfmpegPlan), null);
  assert.match(
    resolveLiveSettingsHints({ camera: subOnlyAudioCam, plan: subOnlyFfmpegPlan, hasFfmpeg: true }).transportHint || '',
    /仅支持 HLS \+ AAC/,
  );

  // Sub stream has audio, main stream lacks audio, no FFmpeg -> neither mode usable
  const unusablePlan = resolveLiveStreamPlan({
    camera: subOnlyAudioCam,
    qualityPref: 'sub',
    hostChannel: 'lan_browser',
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: true,
    preferredAudioMode: 'hls_aac',
    preferredTransport: 'hls',
    hasFfmpeg: false,
  });
  assert.equal(unusablePlan.hasAudioTrack, false);
  assert.equal(unusablePlan.canUseHlsAac, false);
  assert.equal(unusablePlan.canUseWsAudio, false);
  assert.equal(unusablePlan.effectiveAudioMode, null);
  assert.match(
    resolveLiveSettingsHints({ camera: subOnlyAudioCam, plan: unusablePlan, hasFfmpeg: false }).audioHint || '',
    /FFmpeg/,
  );
});

test('nvrFullscreenOrientation detects mobile touch, gravity landscape direction, and rotated scrubbing', () => {
  // Phone touch screen
  assert.equal(
    detectTouchMobileDevice({
      navigator: { maxTouchPoints: 5 },
      matchMedia: (q) => ({ matches: q === '(any-pointer: coarse)' }),
    }),
    true,
  );
  // Regular desktop
  assert.equal(
    detectTouchMobileDevice({
      navigator: { maxTouchPoints: 0 },
      matchMedia: (q) => ({ matches: q === '(hover: hover) and (pointer: fine)' }),
    }),
    false,
  );
  // Touchscreen laptop with fine hoverable pointer must NOT trigger portrait 90deg CSS rotation
  assert.equal(
    detectTouchMobileDevice({
      navigator: { maxTouchPoints: 10 },
      matchMedia: (q) => ({ matches: q === '(hover: hover) and (pointer: fine)' || q === '(any-pointer: coarse)' }),
    }),
    false,
  );

  // Portrait viewport check
  assert.equal(isPortraitViewport({ innerWidth: 390, innerHeight: 844 }), true);
  assert.equal(isPortraitViewport({ innerWidth: 844, innerHeight: 390 }), false);
  assert.equal(
    isPortraitViewport({
      innerWidth: 0,
      innerHeight: 0,
      matchMedia: (q) => ({ matches: q === '(orientation: portrait)' }),
    }),
    true,
  );

  // iOS gravity inversion detection
  assert.equal(isIosGravityInverted({ userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0)' }), true);
  assert.equal(isIosGravityInverted({ userAgent: 'Mozilla/5.0 (Linux; Android 14)' }), false);
  assert.equal(isIosGravityInverted({ platform: 'MacIntel', maxTouchPoints: 5 }), true);

  // DeviceMotion landscape detection (Android & iOS)
  assert.equal(resolveGravityLandscapeDirection({ kind: 'motion', x: 9.2, y: 0.4, isIos: false }), 'cw');
  assert.equal(resolveGravityLandscapeDirection({ kind: 'motion', x: -9.2, y: -0.4, isIos: false }), 'ccw');
  assert.equal(resolveGravityLandscapeDirection({ kind: 'motion', x: -9.2, y: -0.4, isIos: true }), 'cw');
  assert.equal(resolveGravityLandscapeDirection({ kind: 'motion', x: 9.2, y: 0.4, isIos: true }), 'ccw');
  // Upright or flat returns null so caller keeps prior direction or defaults to 'cw'
  assert.equal(resolveGravityLandscapeDirection({ kind: 'motion', x: 0.3, y: 9.5, isIos: false }), null);
  assert.equal(resolveGravityLandscapeDirection({ kind: 'motion', x: 0.1, y: 0.2, isIos: false }), null);
  assert.equal(resolveGravityLandscapeDirection({ kind: 'motion', x: null, y: 0 }), null);

  // DeviceOrientation fallback
  assert.equal(resolveGravityLandscapeDirection({ kind: 'orientation', beta: 0, gamma: -80 }), 'cw');
  assert.equal(resolveGravityLandscapeDirection({ kind: 'orientation', beta: 0, gamma: 80 }), 'ccw');
  assert.equal(resolveGravityLandscapeDirection({ kind: 'orientation', beta: 85, gamma: 0 }), null);
  assert.equal(resolveGravityLandscapeDirection({ kind: 'orientation', beta: 5, gamma: 5 }), null);

  // Rotated progress track fraction mapping and clamping
  const rect = { left: 100, top: 200, width: 400, height: 300 };
  assert.equal(computeRotatedTrackFraction({ clientX: 100, clientY: 250, rect, rotation: 'none' }), 0);
  assert.equal(computeRotatedTrackFraction({ clientX: 300, clientY: 250, rect, rotation: 'none' }), 0.5);
  assert.equal(computeRotatedTrackFraction({ clientX: 600, clientY: 250, rect, rotation: 'none' }), 1);
  assert.equal(computeRotatedTrackFraction({ clientX: 50, clientY: 250, rect, rotation: 'none' }), 0);

  // cw (+90deg): local X runs top -> bottom along clientY
  assert.equal(computeRotatedTrackFraction({ clientX: 200, clientY: 200, rect, rotation: 'cw' }), 0);
  assert.equal(computeRotatedTrackFraction({ clientX: 200, clientY: 350, rect, rotation: 'cw' }), 0.5);
  assert.equal(computeRotatedTrackFraction({ clientX: 200, clientY: 500, rect, rotation: 'cw' }), 1);
  assert.equal(computeRotatedTrackFraction({ clientX: 200, clientY: 600, rect, rotation: 'cw' }), 1);

  // ccw (-90deg): local X runs bottom -> top along clientY
  assert.equal(computeRotatedTrackFraction({ clientX: 200, clientY: 500, rect, rotation: 'ccw' }), 0);
  assert.equal(computeRotatedTrackFraction({ clientX: 200, clientY: 350, rect, rotation: 'ccw' }), 0.5);
  assert.equal(computeRotatedTrackFraction({ clientX: 200, clientY: 200, rect, rotation: 'ccw' }), 1);
  assert.equal(computeRotatedTrackFraction({ clientX: 200, clientY: 100, rect, rotation: 'ccw' }), 1);

  // Zero-sized track safely returns 0
  assert.equal(
    computeRotatedTrackFraction({ clientX: 10, clientY: 10, rect: { left: 0, top: 0, width: 0, height: 0 }, rotation: 'cw' }),
    0,
  );
});

test('NVR live quality persistence and hints handle auto/main/sub, missing sub-stream, and storage errors', () => {
  const mem = new Map<string, string>();
  const storage = {
    getItem: (key: string) => mem.get(key) ?? null,
    setItem: (key: string, value: string) => {
      mem.set(key, value);
    },
    removeItem: (key: string) => {
      mem.delete(key);
    },
  };

  assert.equal(readStoredNvrLiveQuality(storage), 'auto');
  writeStoredNvrLiveQuality('main', storage);
  assert.equal(mem.get(NVR_LIVE_QUALITY_STORAGE_KEY), 'main');
  assert.equal(readStoredNvrLiveQuality(storage), 'main');
  writeStoredNvrLiveQuality('sub', storage);
  assert.equal(mem.get(NVR_LIVE_QUALITY_STORAGE_KEY), 'sub');
  assert.equal(readStoredNvrLiveQuality(storage), 'sub');
  writeStoredNvrLiveQuality('auto', storage);
  assert.equal(mem.has(NVR_LIVE_QUALITY_STORAGE_KEY), false);
  assert.equal(readStoredNvrLiveQuality(storage), 'auto');

  mem.set(NVR_LIVE_QUALITY_STORAGE_KEY, 'corrupt-value');
  assert.equal(readStoredNvrLiveQuality(storage), 'auto');

  const throwingStorage = {
    getItem: () => {
      throw new Error('blocked');
    },
    setItem: () => {
      throw new Error('quota');
    },
    removeItem: () => {
      throw new Error('blocked');
    },
  };
  assert.equal(readStoredNvrLiveQuality(throwingStorage), 'auto');
  assert.doesNotThrow(() => writeStoredNvrLiveQuality('sub', throwingStorage));
  assert.doesNotThrow(() => writeStoredNvrLiveQuality('auto', throwingStorage));

  const dualCam = makeCamera();
  const basePlanOpts = {
    camera: dualCam,
    hostChannel: 'lan_browser' as const,
    viewportWidth: 1280,
    canPlayHevc: true,
    audioWanted: false,
    preferredAudioMode: 'hls_aac' as const,
    preferredTransport: 'hls' as const,
    hasFfmpeg: true,
  };
  const autoHints = resolveLiveSettingsHints({
    camera: dualCam,
    plan: resolveLiveStreamPlan({ ...basePlanOpts, qualityPref: 'auto' }),
    hasFfmpeg: true,
    qualityPref: 'auto',
  });
  assert.match(autoHints.qualityHint || '', /智能|移动端流畅开播/);

  const mainHints = resolveLiveSettingsHints({
    camera: dualCam,
    plan: resolveLiveStreamPlan({ ...basePlanOpts, qualityPref: 'main' }),
    hasFfmpeg: true,
    qualityPref: 'main',
  });
  assert.match(mainHints.qualityHint || '', /记住主码流/);

  const subHints = resolveLiveSettingsHints({
    camera: dualCam,
    plan: resolveLiveStreamPlan({ ...basePlanOpts, qualityPref: 'sub' }),
    hasFfmpeg: true,
    qualityPref: 'sub',
  });
  assert.match(subHints.qualityHint || '', /记住子码流/);

  const hevcFallbackPlan = resolveLiveStreamPlan({
    ...basePlanOpts,
    canPlayHevc: false,
    qualityPref: 'main',
  });
  assert.equal(hevcFallbackPlan.hevcFallbackToSub, true);
  assert.match(
    resolveLiveSettingsHints({
      camera: dualCam,
      plan: hevcFallbackPlan,
      hasFfmpeg: true,
      qualityPref: 'main',
    }).qualityHint || '',
    /HEVC/,
  );

  const mainOnlyCam = makeCamera({ subUrlMasked: '', hasSubCredentials: false });
  const mainOnlySubPrefHints = resolveLiveSettingsHints({
    camera: mainOnlyCam,
    plan: resolveLiveStreamPlan({ ...basePlanOpts, camera: mainOnlyCam, qualityPref: 'sub' }),
    hasFfmpeg: true,
    qualityPref: 'sub',
  });
  assert.match(mainOnlySubPrefHints.qualityHint || '', /未配置子码流.*不影响其他摄像机/);

  const mainOnlyAutoHints = resolveLiveSettingsHints({
    camera: mainOnlyCam,
    plan: resolveLiveStreamPlan({ ...basePlanOpts, camera: mainOnlyCam, qualityPref: 'auto' }),
    hasFfmpeg: true,
    qualityPref: 'auto',
  });
  assert.match(mainOnlyAutoHints.qualityHint || '', /未配置子码流.*高清主码流/);
});

test('paginateEnabledNvrGridCameras slices 4-up pages and clamps after camera disable or removal', () => {
  const empty = paginateEnabledNvrGridCameras([makeCamera({ id: 'off-1', enabled: false })], 1);
  assert.deepEqual(empty, {
    items: [],
    page: 1,
    totalPages: 1,
    totalEnabled: 0,
    startIndex: 0,
    endIndex: 0,
  });

  const fourEnabled = [
    makeCamera({ id: 'cam-1', enabled: true }),
    makeCamera({ id: 'cam-off', enabled: false }),
    makeCamera({ id: 'cam-2', enabled: true }),
    makeCamera({ id: 'cam-3', enabled: true }),
    makeCamera({ id: 'cam-4', enabled: true }),
  ];
  const singlePage = paginateEnabledNvrGridCameras(fourEnabled, 1);
  assert.deepEqual(
    singlePage.items.map((c) => c.id),
    ['cam-1', 'cam-2', 'cam-3', 'cam-4'],
  );
  assert.equal(singlePage.page, 1);
  assert.equal(singlePage.totalPages, 1);
  assert.equal(singlePage.totalEnabled, 4);
  assert.equal(singlePage.startIndex, 1);
  assert.equal(singlePage.endIndex, 4);

  const sixEnabled = [
    ...fourEnabled,
    makeCamera({ id: 'cam-5', enabled: true }),
    makeCamera({ id: 'cam-6', enabled: true }),
  ];
  const page1 = paginateEnabledNvrGridCameras(sixEnabled, 1);
  assert.deepEqual(
    page1.items.map((c) => c.id),
    ['cam-1', 'cam-2', 'cam-3', 'cam-4'],
  );
  assert.equal(page1.page, 1);
  assert.equal(page1.totalPages, 2);
  assert.equal(page1.totalEnabled, 6);
  assert.equal(page1.startIndex, 1);
  assert.equal(page1.endIndex, 4);

  const page2 = paginateEnabledNvrGridCameras(sixEnabled, 2);
  assert.deepEqual(
    page2.items.map((c) => c.id),
    ['cam-5', 'cam-6'],
  );
  assert.equal(page2.page, 2);
  assert.equal(page2.totalPages, 2);
  assert.equal(page2.totalEnabled, 6);
  assert.equal(page2.startIndex, 5);
  assert.equal(page2.endIndex, 6);

  // Five enabled cameras: page 2 has a single camera (startIndex === endIndex === 5).
  const fiveEnabled = sixEnabled.slice(0, -1);
  const fivePage2 = paginateEnabledNvrGridCameras(fiveEnabled, 2);
  assert.deepEqual(
    fivePage2.items.map((c) => c.id),
    ['cam-5'],
  );
  assert.equal(fivePage2.startIndex, 5);
  assert.equal(fivePage2.endIndex, 5);

  // Disabling or removing cameras while on page 2 clamps back to page 1 with non-empty items.
  const reduced = sixEnabled.map((cam) =>
    cam.id === 'cam-4' || cam.id === 'cam-5' || cam.id === 'cam-6' ? { ...cam, enabled: false } : cam,
  );
  const clampedAfterDisable = paginateEnabledNvrGridCameras(reduced, 2);
  assert.deepEqual(
    clampedAfterDisable.items.map((c) => c.id),
    ['cam-1', 'cam-2', 'cam-3'],
  );
  assert.equal(clampedAfterDisable.page, 1);
  assert.equal(clampedAfterDisable.totalPages, 1);
  assert.equal(clampedAfterDisable.totalEnabled, 3);
  assert.equal(clampedAfterDisable.startIndex, 1);
  assert.equal(clampedAfterDisable.endIndex, 3);

  // Invalid / out-of-range page numbers clamp safely.
  assert.equal(paginateEnabledNvrGridCameras(sixEnabled, 0).page, 1);
  assert.equal(paginateEnabledNvrGridCameras(sixEnabled, -3).page, 1);
  assert.equal(paginateEnabledNvrGridCameras(sixEnabled, Number.NaN).page, 1);
  assert.equal(paginateEnabledNvrGridCameras(sixEnabled, 99).page, 2);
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
