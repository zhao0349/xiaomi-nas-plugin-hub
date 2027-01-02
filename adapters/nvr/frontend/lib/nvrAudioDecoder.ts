/**
 * Pure TypeScript MiBeeNvr WebSocket audio decoder (G.711 A-law / u-law via Web Audio API).
 *
 * Wire format (MiBeeNvr v0.15.0 internal/wsstream):
 * - 0x05 AudioCodecInfo: {type:1}{codec:1}{sampleRate:4_BE}{channels:1}[config...]
 *   codec: 0x01=ulaw, 0x02=alaw, 0x03=opus, 0x04=aac
 * - 0x03 AudioFrame: {type:1}{pts:8_BE}{codec:1}{dataLen:4_BE}{data}
 * - 0xFF EOS: {type:1}
 */

export const WS_MSG_AUDIO_FRAME = 0x03;
export const WS_MSG_AUDIO_CODEC_INFO = 0x05;
export const WS_MSG_EOS = 0xff;

export const WS_AUDIO_CODEC_ULAW = 0x01;
export const WS_AUDIO_CODEC_ALAW = 0x02;
export const WS_AUDIO_CODEC_OPUS = 0x03;
export const WS_AUDIO_CODEC_AAC = 0x04;

export interface ParsedWsAudioCodecInfo {
  kind: 'codec_info';
  codecId: number;
  sampleRate: number;
  channels: number;
  config: Uint8Array;
}

export interface ParsedWsAudioFrame {
  kind: 'audio_frame';
  pts90k: number;
  codecId: number;
  payload: Uint8Array;
}

export interface ParsedWsEos {
  kind: 'eos';
}

export type ParsedNvrWsAudioMessage =
  | ParsedWsAudioCodecInfo
  | ParsedWsAudioFrame
  | ParsedWsEos
  | { kind: 'other'; msgType: number };

const ALAW_TABLE = new Float32Array(256);
const ULAW_TABLE = new Float32Array(256);

(function initG711Tables() {
  for (let i = 0; i < 256; i++) {
    // ITU-T G.711 A-law decode
    const a = i ^ 0x55;
    let t = (a & 0x0f) << 4;
    const aSeg = (a & 0x70) >> 4;
    switch (aSeg) {
      case 0:
        t += 8;
        break;
      case 1:
        t += 0x108;
        break;
      default:
        t += 0x108;
        t <<= aSeg - 1;
        break;
    }
    const aSample = a & 0x80 ? t : -t;
    ALAW_TABLE[i] = aSample / 32768;

    // ITU-T G.711 u-law decode
    const u = ~i & 0xff;
    let mu = ((u & 0x0f) << 3) + 0x84;
    mu <<= (u & 0x70) >> 4;
    const uSample = u & 0x80 ? 0x84 - mu : mu - 0x84;
    ULAW_TABLE[i] = uSample / 32768;
  }
})();

export function decodeAlawToFloat32(bytes: Uint8Array): Float32Array {
  const out = new Float32Array(bytes.length);
  for (let i = 0; i < bytes.length; i++) {
    out[i] = ALAW_TABLE[bytes[i]];
  }
  return out;
}

export function decodeUlawToFloat32(bytes: Uint8Array): Float32Array {
  const out = new Float32Array(bytes.length);
  for (let i = 0; i < bytes.length; i++) {
    out[i] = ULAW_TABLE[bytes[i]];
  }
  return out;
}

export function parseNvrWsAudioFrame(buffer: ArrayBuffer): ParsedNvrWsAudioMessage | null {
  if (!buffer || buffer.byteLength < 1) {
    return null;
  }
  const view = new DataView(buffer);
  const msgType = view.getUint8(0);

  if (msgType === WS_MSG_EOS) {
    return { kind: 'eos' };
  }

  if (msgType === WS_MSG_AUDIO_CODEC_INFO) {
    if (buffer.byteLength < 7) {
      return null;
    }
    const codecId = view.getUint8(1);
    const sampleRate = view.getUint32(2, false);
    const channels = Math.max(1, Math.min(2, view.getUint8(6) || 1));
    const config = buffer.byteLength > 7 ? new Uint8Array(buffer, 7) : new Uint8Array(0);
    return {
      kind: 'codec_info',
      codecId,
      sampleRate: sampleRate > 0 ? sampleRate : 8000,
      channels,
      config,
    };
  }

  if (msgType === WS_MSG_AUDIO_FRAME) {
    if (buffer.byteLength < 14) {
      return null;
    }
    const hi = view.getUint32(1, false);
    const lo = view.getUint32(5, false);
    const pts90k = hi * 4294967296 + lo;
    const codecId = view.getUint8(9);
    const dataLen = view.getUint32(10, false);
    if (14 + dataLen > buffer.byteLength) {
      return null;
    }
    return {
      kind: 'audio_frame',
      pts90k,
      codecId,
      payload: new Uint8Array(buffer, 14, dataLen),
    };
  }

  return { kind: 'other', msgType };
}

export interface NvrWsAudioPlayerCallbacks {
  onStatus?: (state: 'connecting' | 'playing' | 'unsupported' | 'closed' | 'error', detail?: string) => void;
}

export class NvrWsAudioPlayer {
  private ws: WebSocket | null = null;
  private ctx: AudioContext | null = null;
  private gain: GainNode | null = null;
  private nextStartTime = 0;
  private codecInfo: ParsedWsAudioCodecInfo | null = null;
  private muted = false;
  private destroyed = false;
  private callbacks: NvrWsAudioPlayerCallbacks;

  constructor(callbacks: NvrWsAudioPlayerCallbacks = {}) {
    this.callbacks = callbacks;
  }

  connect(wsUrl: string): void {
    this.destroy();
    this.destroyed = false;
    if (typeof WebSocket !== 'function') {
      this.callbacks.onStatus?.('unsupported', '当前运行环境不支持 WebSocket 音频');
      return;
    }
    this.callbacks.onStatus?.('connecting');
    try {
      const ws = new WebSocket(wsUrl);
      ws.binaryType = 'arraybuffer';
      this.ws = ws;
      ws.onmessage = (event) => {
        if (this.destroyed || !(event.data instanceof ArrayBuffer)) {
          return;
        }
        const parsed = parseNvrWsAudioFrame(event.data);
        if (!parsed) {
          return;
        }
        if (parsed.kind === 'codec_info') {
          this.handleCodecInfo(parsed);
        } else if (parsed.kind === 'audio_frame') {
          this.handleAudioFrame(parsed);
        } else if (parsed.kind === 'eos') {
          this.callbacks.onStatus?.('closed', '音频流已结束');
          this.destroy();
        }
      };
      ws.onerror = () => {
        if (!this.destroyed) {
          this.callbacks.onStatus?.('error', 'WebSocket 音频通道连接异常');
        }
      };
      ws.onclose = () => {
        if (!this.destroyed) {
          this.callbacks.onStatus?.('closed');
        }
      };
    } catch {
      this.callbacks.onStatus?.('error', '无法创建 WebSocket 音频连接');
    }
  }

  setMuted(nextMuted: boolean): void {
    this.muted = nextMuted;
    if (this.gain && this.ctx) {
      this.gain.gain.setValueAtTime(nextMuted ? 0 : 1, this.ctx.currentTime);
    }
  }

  private handleCodecInfo(info: ParsedWsAudioCodecInfo): void {
    this.codecInfo = info;
    if (info.codecId !== WS_AUDIO_CODEC_ALAW && info.codecId !== WS_AUDIO_CODEC_ULAW) {
      this.callbacks.onStatus?.(
        'unsupported',
        '当前 WebSocket 仅原生解码 G.711 音频，请切换为「HLS + AAC」有声播放',
      );
      return;
    }
    const AudioCtx =
      typeof window !== 'undefined'
        ? (window.AudioContext ||
            (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext)
        : undefined;
    if (!AudioCtx) {
      this.callbacks.onStatus?.('unsupported', '浏览器不支持 Web Audio API');
      return;
    }
    try {
      const ctx = new AudioCtx({ sampleRate: info.sampleRate });
      const gain = ctx.createGain();
      gain.gain.value = this.muted ? 0 : 1;
      gain.connect(ctx.destination);
      if (ctx.state === 'suspended') {
        void ctx.resume().catch(() => undefined);
      }
      this.ctx = ctx;
      this.gain = gain;
      this.nextStartTime = ctx.currentTime + 0.08;
      this.callbacks.onStatus?.('playing');
    } catch {
      this.callbacks.onStatus?.('error', '初始化 Web Audio 音频上下文失败');
    }
  }

  private handleAudioFrame(frame: ParsedWsAudioFrame): void {
    if (!this.ctx || !this.gain || !this.codecInfo || this.muted) {
      return;
    }
    if (this.ctx.state === 'suspended') {
      void this.ctx.resume().catch(() => undefined);
    }
    let samples: Float32Array;
    if (frame.codecId === WS_AUDIO_CODEC_ALAW) {
      samples = decodeAlawToFloat32(frame.payload);
    } else if (frame.codecId === WS_AUDIO_CODEC_ULAW) {
      samples = decodeUlawToFloat32(frame.payload);
    } else {
      return;
    }
    if (!samples.length) {
      return;
    }
    const sampleRate = this.codecInfo.sampleRate || 8000;
    const buffer = this.ctx.createBuffer(1, samples.length, sampleRate);
    buffer.getChannelData(0).set(samples);

    const now = this.ctx.currentTime;
    // Clamp runaway latency or buffer underrun while keeping playback continuous.
    if (this.nextStartTime < now || this.nextStartTime > now + 0.45) {
      this.nextStartTime = now + 0.05;
    }
    const source = this.ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(this.gain);
    source.start(this.nextStartTime);
    this.nextStartTime += buffer.duration;
  }

  destroy(): void {
    this.destroyed = true;
    if (this.ws) {
      try {
        this.ws.close();
      } catch {
        // Ignore close error
      }
      this.ws = null;
    }
    if (this.ctx) {
      try {
        void this.ctx.close();
      } catch {
        // Ignore audio context close error
      }
      this.ctx = null;
      this.gain = null;
    }
    this.codecInfo = null;
    this.nextStartTime = 0;
  }
}
