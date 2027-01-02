import {
  deriveImmediateChildDirectories,
  normalizeDirectoryPath,
} from '../../../frontend/src/lib/folderBrowserState';
import { SONGLOFT_COVER_SVGS } from '../shims/songloftCovers';
import {
  errorResponse,
  jsonResponse,
  svgResponse,
  validateDemoCreateSubfolder,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

const SONGLOFT_POOL_ROOT = '/nas/pool0/u10001/data';
// A deliberately non-scannable, illustrative PNG. Demo QR codes never direct a phone to a real login.
const DEMO_QR_PNG = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAKAAAACgAQAAAACjtFqAAAAAzUlEQVR42u1VwQ3CMBCz2/7JgwnYA9FNYBb2QKwSiTkQKxTxLubRUkJaQQVRCVLycqwod4ktH4X+ypDID8kCIAA039rCOPuE2gY7GKDQmea+bWDUwrGI2UuQIAkS8g4G0J2PLV+f7Mwx+duZculbsl7O96XjJanCqj5edqcGOl4yuJr+nZntF1I5UJ12gKy0rXxS6wU3vsHyA2Dj+Lrkuh+SJMmnXI5/bgYr5MxNjMlkJ5f/YG7WNBNrNFNYjby5OUojvU8beudSgkVG3gBuHz7mXOlWKQAAAABJRU5ErkJggg==';
const INITIAL_SONGLOFT_DIRS: readonly string[] = [
  SONGLOFT_POOL_ROOT,
  `${SONGLOFT_POOL_ROOT}/Music`,
  `${SONGLOFT_POOL_ROOT}/Music/HiRes`,
  `${SONGLOFT_POOL_ROOT}/Music/Lossless`,
  `${SONGLOFT_POOL_ROOT}/Music/Podcasts`,
  `${SONGLOFT_POOL_ROOT}/Downloads`,
  `${SONGLOFT_POOL_ROOT}/Media`,
];

function isInsideSongloftPool(logicalPath: string): boolean {
  if (
    !logicalPath ||
    logicalPath.includes('..') ||
    logicalPath.split('/').some((seg) => seg === '.' || seg === '..')
  ) {
    return false;
  }
  return logicalPath === SONGLOFT_POOL_ROOT || logicalPath.startsWith(`${SONGLOFT_POOL_ROOT}/`);
}

function okJson(payload: Record<string, unknown> = {}): Response {
  return jsonResponse({ ok: true, ...payload });
}

interface SongRecord {
  id: number;
  title: string;
  artist: string;
  album: string;
  duration: number;
}

interface PlaylistRecord {
  id: number;
  name: string;
  isLibrary: boolean;
  songIds: number[];
}

interface PlaybackState {
  state: 'playing' | 'paused' | 'stopped';
  position: number;
  startedAtMs: number;
  mode: 'order' | 'random' | 'single' | 'loop';
  songId: number;
  playlistId: number;
  deviceId: string;
  accountId?: string;
}

const INITIAL_SONGS: SongRecord[] = [
  { id: 101, title: '夜曲（Studio Master）', artist: '林深 · Chamber Ensemble', album: 'Midnight Studio', duration: 248 },
  { id: 102, title: '晨光微露', artist: '苏禾', album: 'Morning Breeze', duration: 215 },
  { id: 103, title: '旧磁带里的夏天', artist: '白屿乐队', album: 'Acoustic Session', duration: 274 },
  { id: 104, title: '霓虹雨夜 FM', artist: 'Clockwork Trio', album: 'City Lights FM', duration: 196 },
  { id: 105, title: '松风与月', artist: '沈舟', album: 'Midnight Studio', duration: 263 },
  { id: 106, title: '海平面以北', artist: '远航电台', album: 'Morning Breeze', duration: 231 },
  { id: 107, title: '木吉他即兴 No.3', artist: '白屿乐队', album: 'Acoustic Session', duration: 184 },
  { id: 108, title: '午夜末班车', artist: 'Clockwork Trio', album: 'City Lights FM', duration: 222 },
];

export class SongloftMock implements DemoEndpointHandler {
  private running = true;
  private sources: string[] = ['/nas/pool0/u10001/data/Music/HiRes', '/nas/pool0/u10001/data/Music/Lossless'];
  private includeVideo = false;
  private serverUrl = 'http://192.168.31.10:18123';
  private scanStatus = 'idle';
  private directories: string[] = [];
  private songs: SongRecord[] = [];
  private playlists: PlaylistRecord[] = [];
  private nextPlaylistId = 10;
  private accounts: Array<{ id: string; name: string; loggedIn: boolean }> = [];
  private qrSequence = 0;
  private qrFlows = new Map<string, number>();
  private pwSequence = 0;
  private pwFlows = new Map<string, { account: string; stage: 'captcha' | 'twofa'; pushPolls: number }>();
  private cloudPlayback!: PlaybackState;
  private localPlayback!: PlaybackState;

  constructor() {
    this.reset();
  }

  reset(): void {
    this.running = true;
    this.sources = ['/nas/pool0/u10001/data/Music/HiRes', '/nas/pool0/u10001/data/Music/Lossless'];
    this.includeVideo = false;
    this.serverUrl = 'http://192.168.31.10:18123';
    this.scanStatus = 'idle';
    this.directories = [...INITIAL_SONGLOFT_DIRS];
    this.songs = INITIAL_SONGS.map((s) => ({ ...s }));
    this.playlists = [
      { id: 1, name: '全部曲库', isLibrary: true, songIds: INITIAL_SONGS.map((s) => s.id) },
      { id: 2, name: '客厅晚安歌单', isLibrary: false, songIds: [101, 102, 105, 107] },
      { id: 3, name: '周末宅家氛围', isLibrary: false, songIds: [103, 104, 106, 108] },
    ];
    this.nextPlaylistId = 10;
    this.accounts = [{ id: 'mi-10001', name: '机主小米账号 (188****8820)', loggedIn: true }];
    this.qrFlows.clear();
    this.pwFlows.clear();
    this.cloudPlayback = {
      state: 'playing',
      position: 54,
      startedAtMs: Date.now(),
      mode: 'loop',
      songId: 101,
      playlistId: 2,
      deviceId: 'xiaoai-pro-living',
      accountId: 'mi-10001',
    };
    this.localPlayback = {
      state: 'stopped',
      position: 0,
      startedAtMs: Date.now(),
      mode: 'order',
      songId: 103,
      playlistId: 3,
      deviceId: 'dlna-kef-lsx',
    };
  }

  private livePosition(pb: PlaybackState): { position: number; song: SongRecord | null; duration: number } {
    const song = this.songs.find((s) => s.id === pb.songId) ?? this.songs[0] ?? null;
    const duration = song?.duration ?? 240;
    if (pb.state !== 'playing') {
      return { position: Math.min(duration, Math.max(0, pb.position)), song, duration };
    }
    const elapsed = (Date.now() - pb.startedAtMs) / 1000;
    const nextPos = pb.position + elapsed;
    if (nextPos >= duration) {
      pb.position = 0;
      pb.startedAtMs = Date.now();
      return { position: 0, song, duration };
    }
    return { position: Number(nextPos.toFixed(1)), song, duration };
  }

  private buildPlaybackPayload(isLocal: boolean) {
    const pb = isLocal ? this.localPlayback : this.cloudPlayback;
    const peer = isLocal ? this.cloudPlayback : this.localPlayback;
    const { position, song, duration } = this.livePosition(pb);
    const playlist = this.playlists.find((p) => p.id === pb.playlistId);
    const peerSong = this.songs.find((s) => s.id === peer.songId);
    return {
      ok: true,
      state: pb.state,
      position,
      positionConfirmed: true,
      positionEstimated: false,
      positionSampledAtMs: Date.now(),
      positionSampleAgeMs: 45,
      duration,
      mode: pb.mode,
      song: song ? { id: song.id, title: song.title, artist: song.artist } : null,
      playlistId: pb.playlistId,
      playlistName: playlist?.name ?? '',
      otherPlayback:
        peer.state === 'playing'
          ? {
              mode: isLocal ? ('cloud' as const) : ('local' as const),
              state: 'playing' as const,
              songTitle: peerSong?.title,
              deviceId: peer.deviceId,
              accountId: peer.accountId,
            }
          : null,
    };
  }

  private mutatePlayer(isLocal: boolean, cmd: string, body: Record<string, unknown>): Response {
    const pb = isLocal ? this.localPlayback : this.cloudPlayback;
    const peer = isLocal ? this.cloudPlayback : this.localPlayback;
    if ((cmd === 'play' || cmd === 'toggle') && peer.state === 'playing' && !body.confirmTakeover) {
      const peerSong = this.songs.find((s) => s.id === peer.songId);
      return errorResponse(
        `另一播放方式正在通过${isLocal ? '小米云' : ' DLNA '}播放，确认后将切换并接管播放。`,
        409,
        {
          errorCode: 'OTHER_MODE_PLAYING',
          otherPlayback: {
            mode: isLocal ? 'cloud' : 'local',
            state: 'playing',
            songTitle: peerSong?.title,
            deviceId: peer.deviceId,
            accountId: peer.accountId,
          },
        },
      );
    }
    if (body.confirmTakeover && peer.state === 'playing') {
      peer.position = this.livePosition(peer).position;
      peer.state = 'paused';
    }
    if (body.deviceId) pb.deviceId = String(body.deviceId);
    if (body.accountId) pb.accountId = String(body.accountId);

    if (cmd === 'play') {
      const plId = Number(body.playlistId ?? pb.playlistId);
      const pl = this.playlists.find((p) => p.id === plId) ?? this.playlists[0];
      pb.playlistId = pl.id;
      const requestedSongId = Number(body.songId ?? 0);
      pb.songId = pl.songIds.includes(requestedSongId) ? requestedSongId : (pl.songIds[0] ?? this.songs[0].id);
      pb.position = 0;
      pb.startedAtMs = Date.now();
      pb.state = 'playing';
      if (body.mode) pb.mode = body.mode as PlaybackState['mode'];
      return jsonResponse({ ok: true });
    }
    if (cmd === 'toggle') {
      const snap = this.livePosition(pb);
      if (pb.state === 'playing') {
        pb.position = snap.position;
        pb.state = 'paused';
      } else {
        pb.position = snap.position;
        pb.startedAtMs = Date.now();
        pb.state = 'playing';
      }
      return jsonResponse({ ok: true });
    }
    if (cmd === 'next' || cmd === 'previous') {
      const pl = this.playlists.find((p) => p.id === pb.playlistId) ?? this.playlists[0];
      const idx = Math.max(0, pl.songIds.indexOf(pb.songId));
      const delta = cmd === 'next' ? 1 : -1;
      const nextIdx = (idx + delta + pl.songIds.length) % Math.max(1, pl.songIds.length);
      pb.songId = pl.songIds[nextIdx] ?? pb.songId;
      pb.position = 0;
      pb.startedAtMs = Date.now();
      pb.state = 'playing';
      return jsonResponse({ ok: true });
    }
    if (cmd === 'seek') {
      const pos = Math.max(0, Number(body.position ?? 0));
      pb.position = pos;
      pb.startedAtMs = Date.now();
      return jsonResponse({ ok: true, seekPending: false, position: pos });
    }
    if (cmd === 'mode') {
      if (body.mode) pb.mode = body.mode as PlaybackState['mode'];
      return jsonResponse({ ok: true });
    }
    return errorResponse(`Unsupported player command: ${cmd}`, 404);
  }

  handle(req: DemoRequestContext): Response {
    const p = req.path;
    if (p === '/api/local/state' && req.method === 'GET') {
      return okJson({
        running: this.running,
        libraryPath: this.sources[0] ?? '/nas/pool0/u10001/data/Music',
        serverUrl: this.serverUrl,
        suggestedUrls: ['http://192.168.31.10:18123', 'https://nas.local:18443/apps/songloft'],
        scan: {
          status: this.scanStatus,
          scanned_files: this.songs.length,
          total_files: this.songs.length,
          local_song_count: this.songs.length,
          failed_files: 0,
        },
      });
    }
    if (p === '/api/engine/start' && req.method === 'POST') {
      this.running = true;
      return jsonResponse({ ok: true });
    }
    if (p === '/api/engine/stop' && req.method === 'POST') {
      this.running = false;
      return jsonResponse({ ok: true });
    }
    if (p === '/api/cover' && req.method === 'GET') {
      const songId = Number(req.searchParams.get('songId') ?? '0') || 0;
      return svgResponse(SONGLOFT_COVER_SVGS[Math.abs(songId) % SONGLOFT_COVER_SVGS.length]);
    }
    if (p === '/api/accounts' && req.method === 'GET') {
      return okJson({ accounts: this.accounts });
    }
    if (p === '/api/auth/qrcode' && req.method === 'POST') {
      const acctId = `mi-demo-${++this.qrSequence}`;
      this.qrFlows.set(acctId, 0);
      return okJson({
        accountId: acctId,
        loginUrl: `https://account.xiaomi.com/pass/serviceLogin?demo=${acctId}`,
        qrUrl: DEMO_QR_PNG,
      });
    }
    if (p === '/api/auth/cancel' && req.method === 'POST') {
      this.qrFlows.delete(req.bodyJson<{ accountId?: string }>().accountId || '');
      return okJson();
    }
    if (p === '/api/auth/poll' && req.method === 'POST') {
      const id = req.bodyJson<{ accountId?: string }>().accountId || '';
      const polls = this.qrFlows.get(id);
      if (polls === undefined) return okJson({ state: 'error', message: '本次扫码会话已结束，请重新绑定。' });
      this.qrFlows.set(id, polls + 1);
      if (polls < 2) {
        return okJson({ state: 'waiting', message: '等待授权中…' });
      }
      this.qrFlows.delete(id);
      if (!this.accounts.some((a) => a.id === id)) {
        this.accounts.push({ id, name: '书房小米账号 (Demo)', loggedIn: true });
      }
      return okJson({ state: 'success', message: '小米账号已绑定。' });
    }
    if (p === '/api/auth/password/start' && req.method === 'POST') {
      const body = req.bodyJson<{ account?: string; password?: string; captchaCode?: string; flowId?: string }>();
      const account = String(body.account || '').trim();
      const password = String(body.password || '');
      if (!account || !password) {
        return errorResponse('请填写小米账号和密码', 400, { errorCode: 'LOGIN_INVALID_INPUT' });
      }
      if (!body.flowId && account.toLowerCase().includes('captcha')) {
        const flowId = `sl-pw-demo-${++this.pwSequence}`;
        this.pwFlows.set(flowId, { account, stage: 'captcha', pushPolls: 0 });
        return okJson({ status: 'captcha_required', flowId, captchaDataUrl: DEMO_QR_PNG });
      }
      if (body.flowId) {
        const flow = this.pwFlows.get(body.flowId);
        if (!flow) return errorResponse('登录会话不存在或已过期', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
        if (!String(body.captchaCode || '').trim()) {
          return errorResponse('请输入图形验证码', 400, { errorCode: 'LOGIN_INVALID_CODE' });
        }
        flow.stage = 'twofa';
        return okJson({
          status: 'twofa_required',
          flowId: body.flowId,
          channel: 'device_push',
          devices: ['Xiaomi 14 Pro (Demo)'],
          challengeSent: false,
          availableChannels: [
            { channel: 'device_push', label: '小米设备推送', devices: ['Xiaomi 14 Pro (Demo)'] },
            { channel: 'phone', label: '手机短信', maskedTarget: '188****8820' },
            { channel: 'email', label: '邮箱', maskedTarget: 'd***@example.com' },
          ],
        });
      }
      const flowId = `sl-pw-demo-${++this.pwSequence}`;
      this.pwFlows.set(flowId, { account, stage: 'twofa', pushPolls: 0 });
      return okJson({
        status: 'twofa_required',
        flowId,
        channel: 'device_push',
        devices: ['Xiaomi 14 Pro (Demo)'],
        challengeSent: false,
        availableChannels: [
          { channel: 'device_push', label: '小米设备推送', devices: ['Xiaomi 14 Pro (Demo)'] },
          { channel: 'phone', label: '手机短信', maskedTarget: '188****8820' },
          { channel: 'email', label: '邮箱', maskedTarget: 'd***@example.com' },
        ],
      });
    }
    if (p === '/api/auth/password/captcha-refresh' && req.method === 'POST') {
      const flowId = String(req.bodyJson<{ flowId?: string }>().flowId || '');
      if (!this.pwFlows.has(flowId)) {
        return errorResponse('登录会话不存在或已过期', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
      }
      return okJson({ flowId, captchaDataUrl: DEMO_QR_PNG });
    }
    if (p === '/api/auth/password/twofa-select' && req.method === 'POST') {
      const body = req.bodyJson<{ flowId?: string; channel?: string }>();
      const flowId = String(body.flowId || '');
      const flow = this.pwFlows.get(flowId);
      if (!flow) return errorResponse('登录会话不存在或已过期', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
      const channel = body.channel || 'device_push';
      flow.pushPolls = 0;
      return okJson({
        status: 'twofa_required',
        flowId,
        channel,
        maskedTarget: channel === 'phone' ? '188****8820' : channel === 'email' ? 'd***@example.com' : '',
        devices: channel === 'device_push' ? ['Xiaomi 14 Pro (Demo)'] : [],
        challengeSent: true,
        resendCooldownSec: 30,
        availableChannels: [
          { channel: 'device_push', label: '小米设备推送', devices: ['Xiaomi 14 Pro (Demo)'] },
          { channel: 'phone', label: '手机短信', maskedTarget: '188****8820' },
          { channel: 'email', label: '邮箱', maskedTarget: 'd***@example.com' },
        ],
      });
    }
    if (p === '/api/auth/password/twofa-status' && req.method === 'GET') {
      const flowId = req.searchParams.get('flowId') || '';
      const flow = this.pwFlows.get(flowId);
      if (!flow) return errorResponse('验证会话不存在或已过期', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
      flow.pushPolls += 1;
      if (flow.pushPolls < 2) {
        return okJson({ flowId, channel: 'device_push', status: 'waiting', error: null, account: null });
      }
      this.pwFlows.delete(flowId);
      const acct = { id: `mi-pw-${this.pwSequence}`, name: '密码验证账号 (Demo)', loggedIn: true };
      if (!this.accounts.some((a) => a.id === acct.id)) this.accounts.push(acct);
      return okJson({ flowId, channel: 'device_push', status: 'completed', error: null, account: acct });
    }
    if (p === '/api/auth/password/verify' && req.method === 'POST') {
      const body = req.bodyJson<{ flowId?: string; code?: string }>();
      const flowId = String(body.flowId || '');
      const flow = this.pwFlows.get(flowId);
      if (!flow) return errorResponse('验证会话不存在或已过期', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
      const code = String(body.code || '').trim();
      if (!/^\d{6}$/.test(code)) {
        return errorResponse('请输入 6 位数字验证码', 400, { errorCode: 'LOGIN_2FA_WRONG' });
      }
      this.pwFlows.delete(flowId);
      const acct = { id: `mi-pw-${this.pwSequence}`, name: '密码验证账号 (Demo)', loggedIn: true };
      if (!this.accounts.some((a) => a.id === acct.id)) this.accounts.push(acct);
      return okJson({ status: 'completed', account: acct });
    }
    if (p === '/api/auth/password/cancel' && req.method === 'POST') {
      const flowId = String(req.bodyJson<{ flowId?: string }>().flowId || '');
      this.pwFlows.delete(flowId);
      return okJson({ cancelled: true });
    }
    if (p === '/api/auth/import' && req.method === 'POST') {
      const body = req.bodyJson<{ curlText?: string; userId?: string; passToken?: string }>();
      const curl = String(body.curlText || '');
      const hasCurl = /userId=/.test(curl) && /passToken=/.test(curl);
      const userId = String(body.userId || '').trim();
      const passToken = String(body.passToken || '').trim();
      const hasManual = /^\d+$/.test(userId) && Boolean(passToken);
      if (!hasCurl && !hasManual) {
        return errorResponse('请提供包含 userId 和 passToken 的 cURL 或手动填写这两项凭据', 400, {
          errorCode: 'IMPORT_INVALID',
        });
      }
      const id = hasManual ? userId : (curl.match(/userId=(\d+)/)?.[1] || '10099');
      const masked = id.length > 4 ? `${id.slice(0, 2)}****${id.slice(-2)}` : id;
      const acct = { id, name: masked, loggedIn: true };
      if (!this.accounts.some((a) => a.id === id)) this.accounts.push(acct);
      return okJson({ account: acct });
    }
    if (p === '/api/auth/logout' && req.method === 'POST') {
      const accountId = String(req.bodyJson<{ accountId?: string }>().accountId || '').trim();
      if (!accountId) {
        return errorResponse('缺少必要参数 accountId', 400);
      }
      const exists = this.accounts.some((a) => a.id === accountId);
      if (!exists) {
        return errorResponse('该小米账号已退出或不存在，请刷新后重试', 404, {
          errorCode: 'ACCOUNT_NOT_FOUND',
        });
      }
      this.accounts = this.accounts.filter((a) => a.id !== accountId);
      if (this.cloudPlayback.accountId === accountId) {
        this.cloudPlayback.state = 'stopped';
        this.cloudPlayback.position = 0;
        this.cloudPlayback.accountId = undefined;
      }
      return okJson({ accountId, loggedOut: true });
    }
    if (p === '/api/devices' && req.method === 'GET') {
      const loggedIn = this.accounts.filter((a) => a.loggedIn);
      const devices = loggedIn.flatMap((a) =>
        a.id === 'mi-10001'
          ? [
              { id: 'xiaoai-pro-living', accountId: a.id, name: 'Xiaomi Sound Pro · 客厅' },
              { id: 'xiaoai-study', accountId: a.id, name: '小爱音箱 Play 增强版 · 书房' },
            ]
          : [{ id: `xiaoai-${a.id}`, accountId: a.id, name: 'Xiaomi Sound Pro · 客厅' }],
      );
      return okJson({ devices });
    }
    if (p === '/api/local/devices' && req.method === 'GET') {
      return okJson({
        devices: [
          { id: 'dlna-kef-lsx', name: 'KEF LSX II · 书桌 Hi-Fi (DLNA)' },
          { id: 'dlna-sonos-era', name: 'Sonos Era 300 · 卧室 (DLNA)' },
        ],
      });
    }
    if (p === '/api/player' && req.method === 'GET') {
      return jsonResponse(this.buildPlaybackPayload(false));
    }
    if (p === '/api/local/player' && req.method === 'GET') {
      return jsonResponse(this.buildPlaybackPayload(true));
    }
    if (p.startsWith('/api/player/') && req.method === 'POST') {
      return this.mutatePlayer(false, p.slice('/api/player/'.length), req.bodyJson());
    }
    if (p.startsWith('/api/local/player/') && req.method === 'POST') {
      return this.mutatePlayer(true, p.slice('/api/local/player/'.length), req.bodyJson());
    }
    if (p === '/api/library/playlists' && req.method === 'GET') {
      return okJson({
        libraryId: 1,
        playlists: this.playlists.map((pl) => ({
          id: pl.id,
          name: pl.name,
          count: pl.songIds.length,
          isLibrary: pl.isLibrary,
        })),
      });
    }
    if (p === '/api/library/songs' && req.method === 'GET') {
      const playlistId = Number(req.searchParams.get('playlistId') ?? '1');
      const q = (req.searchParams.get('q') ?? '').trim().toLowerCase();
      const view = req.searchParams.get('view') ?? '';
      const offset = Math.max(0, Number(req.searchParams.get('offset') ?? '0'));
      const limit = Math.max(1, Number(req.searchParams.get('limit') ?? '50'));
      const pl = this.playlists.find((item) => item.id === playlistId);
      const pool =
        view === 'candidates' && pl
          ? this.songs.filter((s) => !pl.songIds.includes(s.id))
          : pl
            ? (pl.songIds.map((id) => this.songs.find((s) => s.id === id)).filter(Boolean) as SongRecord[])
            : [];
      const filtered = q
        ? pool.filter(
            (s) =>
              s.title.toLowerCase().includes(q) ||
              s.artist.toLowerCase().includes(q) ||
              s.album.toLowerCase().includes(q),
          )
        : pool;
      return okJson({
        songs: filtered.slice(offset, offset + limit),
        total: filtered.length,
      });
    }
    if (p === '/api/library/playlists/create' && req.method === 'POST') {
      const body = req.bodyJson<{ name?: string; songIds?: number[] }>();
      const id = this.nextPlaylistId++;
      this.playlists.push({
        id,
        name: String(body.name || '新建歌单').trim(),
        isLibrary: false,
        songIds: Array.isArray(body.songIds) ? body.songIds.map(Number) : [],
      });
      return jsonResponse({ ok: true, id });
    }
    if (p === '/api/library/playlists/rename' && req.method === 'POST') {
      const body = req.bodyJson<{ playlistId?: number; name?: string }>();
      const pl = this.playlists.find((x) => x.id === Number(body.playlistId) && !x.isLibrary);
      if (!pl) return errorResponse('歌单不存在', 404);
      pl.name = String(body.name || pl.name).trim();
      return jsonResponse({ ok: true });
    }
    if (p === '/api/library/playlists/delete' && req.method === 'POST') {
      const body = req.bodyJson<{ playlistId?: number }>();
      this.playlists = this.playlists.filter((x) => x.isLibrary || x.id !== Number(body.playlistId));
      return jsonResponse({ ok: true });
    }
    if (p === '/api/library/songs/add' && req.method === 'POST') {
      const body = req.bodyJson<{ playlistId?: number; songIds?: number[] }>();
      const pl = this.playlists.find((x) => x.id === Number(body.playlistId));
      if (!pl) return errorResponse('歌单不存在', 404);
      for (const id of Array.isArray(body.songIds) ? body.songIds.map(Number) : []) {
        if (!pl.songIds.includes(id)) pl.songIds.push(id);
      }
      return jsonResponse({ ok: true });
    }
    if (p === '/api/library/songs/remove' && req.method === 'POST') {
      const body = req.bodyJson<{ playlistId?: number; songIds?: number[] }>();
      const pl = this.playlists.find((x) => x.id === Number(body.playlistId));
      if (!pl) return errorResponse('歌单不存在', 404);
      const rm = new Set((body.songIds ?? []).map(Number));
      pl.songIds = pl.songIds.filter((id) => !rm.has(id));
      return jsonResponse({ ok: true });
    }
    if (p === '/api/library/songs/move' && req.method === 'POST') {
      const body = req.bodyJson<{
        playlistId?: unknown;
        songId?: unknown;
        beforeId?: unknown;
        afterId?: unknown;
        fromIndex?: unknown;
        toIndex?: unknown;
      }>();
      const pl = this.playlists.find((x) => x.id === Number(body.playlistId));
      if (!pl) return errorResponse('歌单不存在', 404);
      const hasNewShape =
        body.songId !== undefined || body.beforeId !== undefined || body.afterId !== undefined;
      if (hasNewShape) {
        const hasBefore = body.beforeId !== undefined && body.beforeId !== null;
        const hasAfter = body.afterId !== undefined && body.afterId !== null;
        if (hasBefore === hasAfter) {
          return errorResponse('请选择一首相邻歌曲', 400);
        }
        const songId = Number(body.songId);
        const neighborId = Number(hasBefore ? body.beforeId : body.afterId);
        if (
          !Number.isFinite(songId) ||
          !Number.isFinite(neighborId) ||
          !pl.songIds.includes(songId) ||
          !pl.songIds.includes(neighborId)
        ) {
          return errorResponse('歌曲已移出歌单，请刷新后重试', 409);
        }
        if (songId !== neighborId) {
          const ordered: number[] = [];
          for (const id of pl.songIds) {
            if (id === songId) continue;
            if (id === neighborId && hasBefore) {
              ordered.push(songId);
            }
            ordered.push(id);
            if (id === neighborId && hasAfter) {
              ordered.push(songId);
            }
          }
          pl.songIds = ordered;
        }
        return jsonResponse({ ok: true, id: pl.id, playlistId: pl.id });
      }
      if (
        typeof body.fromIndex === 'number' &&
        typeof body.toIndex === 'number' &&
        Number.isInteger(body.fromIndex) &&
        Number.isInteger(body.toIndex)
      ) {
        const from = body.fromIndex;
        const to = body.toIndex;
        if (from >= 0 && from < pl.songIds.length && to >= 0 && to < pl.songIds.length) {
          const [item] = pl.songIds.splice(from, 1);
          pl.songIds.splice(to, 0, item);
        }
        return jsonResponse({ ok: true, id: pl.id, playlistId: pl.id });
      }
      return errorResponse('请选择一首相邻歌曲', 400);
    }
    if (p === '/api/library/sources') {
      if (req.method === 'GET') {
        return okJson({ sources: this.sources, includeVideo: this.includeVideo });
      }
      if (req.method === 'POST') {
        const body = req.bodyJson<{ sources?: string[]; includeVideo?: boolean }>();
        if (Array.isArray(body.sources)) this.sources = body.sources.map(String);
        this.includeVideo = Boolean(body.includeVideo);
        return jsonResponse({ ok: true });
      }
    }
    if (p === '/api/library/scan' && req.method === 'POST') {
      this.scanStatus = 'idle';
      return jsonResponse({ ok: true });
    }
    if (p === '/api/library/scan/progress' && req.method === 'GET') {
      return okJson({
        status: this.scanStatus,
        scanned_files: this.songs.length,
        total_files: this.songs.length,
        local_song_count: this.songs.length,
        failed_files: 0,
      });
    }
    if (p === '/api/cloud/settings' && req.method === 'GET') {
      return okJson({
        serverUrl: this.serverUrl,
        suggestedUrls: ['http://192.168.31.10:18123', 'https://nas.local:18443/apps/songloft'],
      });
    }
    if (p === '/api/settings' && req.method === 'POST') {
      const body = req.bodyJson<{ serverUrl?: string }>();
      if (body.serverUrl) this.serverUrl = String(body.serverUrl).trim();
      return jsonResponse({ ok: true });
    }
    if (p === '/api/storage/dirs') {
      if (req.method === 'GET') {
        const rawParent = req.searchParams.get('parent') ?? '';
        const targetParent = rawParent.trim()
          ? normalizeDirectoryPath(rawParent)
          : SONGLOFT_POOL_ROOT;
        if (!isInsideSongloftPool(targetParent)) {
          return errorResponse(
            `业务目录必须位于机主常规数据目录 ${SONGLOFT_POOL_ROOT} 内`,
            403,
            { errorCode: 'OUTSIDE_DATA_POOL' },
          );
        }
        if (!this.directories.includes(targetParent)) {
          return okJson({ root: SONGLOFT_POOL_ROOT, directories: [] });
        }
        const children = deriveImmediateChildDirectories(targetParent, this.directories).map(
          (child) => child.path,
        );
        return okJson({
          root: SONGLOFT_POOL_ROOT,
          directories: [targetParent, ...children],
        });
      }
      if (req.method === 'POST') {
        const body = req.bodyJson<{ parent?: unknown; name?: unknown }>();
        if (
          typeof body.parent !== 'string' ||
          !body.parent.trim() ||
          typeof body.name !== 'string'
        ) {
          return errorResponse('需要父目录和目录名', 400);
        }
        const normParent = normalizeDirectoryPath(body.parent);
        if (!isInsideSongloftPool(normParent)) {
          return errorResponse(
            `业务目录必须位于机主常规数据目录 ${SONGLOFT_POOL_ROOT} 内`,
            403,
            { errorCode: 'OUTSIDE_DATA_POOL' },
          );
        }
        const validated = validateDemoCreateSubfolder(
          normParent,
          body.name,
          this.directories,
        );
        if (!validated.ok) {
          return validated.response;
        }
        if (!this.directories.includes(normParent)) {
          this.directories = [...this.directories, normParent];
        }
        if (!this.directories.includes(validated.nextPath)) {
          this.directories = [validated.nextPath, ...this.directories];
        }
        const children = deriveImmediateChildDirectories(normParent, this.directories).map(
          (child) => child.path,
        );
        return okJson({
          path: validated.nextPath,
          directories: [normParent, ...children],
        });
      }
    }
    return errorResponse(`Unsupported songloft endpoint: ${req.method} ${p}`, 404);
  }
}
