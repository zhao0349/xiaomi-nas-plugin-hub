import type { NvrCameraItem } from './nvrState';

export function makeCamera(overrides: Partial<NvrCameraItem> = {}): NvrCameraItem {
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
