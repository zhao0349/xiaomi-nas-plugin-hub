import test from 'node:test';
import assert from 'node:assert/strict';
import {
  NVR_LIVE_QUALITY_STORAGE_KEY,
  applyLiveAudioModeSelection,
  applyLiveTransportModeSelection,
  buildNvrWebSocketUrl,
  paginateEnabledNvrGridCameras,
  readStoredNvrLiveQuality,
  resolveLiveSettingsHints,
  resolveLiveStreamPlan,
  resolveNvrMediaUrl,
  writeStoredNvrLiveQuality,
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
import { buildFlvMediaDataSource } from './nvrPlayer';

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

