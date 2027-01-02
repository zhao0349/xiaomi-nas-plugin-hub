import type { NvrWsAudioPlayerCallbacks } from '../../../adapters/nvr/frontend/lib/nvrAudioDecoder';

export {
  WS_MSG_AUDIO_FRAME,
  WS_MSG_AUDIO_CODEC_INFO,
  WS_MSG_EOS,
  WS_AUDIO_CODEC_ULAW,
  WS_AUDIO_CODEC_ALAW,
  WS_AUDIO_CODEC_OPUS,
  WS_AUDIO_CODEC_AAC,
  decodeAlawToFloat32,
  decodeUlawToFloat32,
  parseNvrWsAudioFrame,
  type ParsedWsAudioCodecInfo,
  type ParsedWsAudioFrame,
  type ParsedWsEos,
  type ParsedNvrWsAudioMessage,
  type NvrWsAudioPlayerCallbacks,
} from '../../../adapters/nvr/frontend/lib/nvrAudioDecoder';

export class NvrWsAudioPlayer {
  private callbacks: NvrWsAudioPlayerCallbacks;

  constructor(callbacks: NvrWsAudioPlayerCallbacks = {}) {
    this.callbacks = callbacks;
  }

  connect(_wsUrl: string): void {
    this.callbacks.onStatus?.('playing');
  }

  setMuted(_nextMuted: boolean): void {
    // No-op in synthetic demo audio shim
  }

  destroy(): void {
    this.callbacks.onStatus?.('closed');
  }
}
