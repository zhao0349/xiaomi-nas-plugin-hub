import { deriveImmediateChildDirectories, normalizeDirectoryPath } from '../../../frontend/src/lib/folderBrowserState';
import { SONGLOFT_COVER_SVGS } from '../shims/songloftCovers';
import {
  dispatchRoutes,
  errorResponse,
  jsonResponse,
  okResponse,
  svgResponse,
  validateDemoCreateSubfolder,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

const POOL_ROOT = '/nas/pool0/u10001/data';
const DEMO_QR_PNG = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAKAAAACgAQAAAACjtFqAAAAAzUlEQVR42u1VwQ3CMBCz2/7JgwnYA9FNYBb2QKwSiTkQKxTxLubRUkJaQQVRCVLycqwod4ktH4X+ypDID8kCIAA039rCOPuE2gY7GKDQmea+bWDUwrGI2UuQIAkS8g4G0J2PLV+f7Mwx+duZculbsl7O96XjJanCqj5edqcGOl4yuJr+nZntF1I5UJ12gKy0rXxS6wU3vsHyA2Dj+Lrkuh+SJMmnXI5/bgYr5MxNjMlkJ5f/YG7WNBNrNFNYjby5OUojvU8beudSgkVG3gBuHz7mXOlWKQAAAABJRU5ErkJggg==';
const INITIAL_DIRS = [
  POOL_ROOT, `${POOL_ROOT}/Music`, `${POOL_ROOT}/Music/HiRes`, `${POOL_ROOT}/Music/Lossless`,
  `${POOL_ROOT}/Music/Podcasts`, `${POOL_ROOT}/Downloads`, `${POOL_ROOT}/Media`,
];

interface SongRecord { id: number; title: string; artist: string; album: string; duration: number }
interface PlaylistRecord { id: number; name: string; isLibrary: boolean; songIds: number[] }
interface PlaybackState {
  state: 'playing' | 'paused' | 'stopped';
  position: number;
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
];

const TWOFA_CHANNELS = [
  { channel: 'device_push', label: '小米设备推送', devices: ['Xiaomi 14 Pro (Demo)'] },
  { channel: 'phone', label: '手机短信', maskedTarget: '188****8820' },
  { channel: 'email', label: '邮箱', maskedTarget: 'd***@example.com' },
];

export class SongloftMock implements DemoEndpointHandler {
  private running = true;
  private sources: string[] = [];
  private includeVideo = false;
  private serverUrl = 'http://192.168.31.10:18123';
  private directories: string[] = [];
  private songs: SongRecord[] = [];
  private playlists: PlaylistRecord[] = [];
  private nextPlaylistId = 10;
  private accounts: Array<{ id: string; name: string; loggedIn: boolean }> = [];
  private seq = 0;
  private cloudPlayback!: PlaybackState;
  private localPlayback!: PlaybackState;

  constructor() {
    this.reset();
  }

  reset(): void {
    this.running = true;
    this.sources = [`${POOL_ROOT}/Music/HiRes`, `${POOL_ROOT}/Music/Lossless`];
    this.includeVideo = false;
    this.serverUrl = 'http://192.168.31.10:18123';
    this.directories = [...INITIAL_DIRS];
    this.songs = INITIAL_SONGS.map((s) => ({ ...s }));
    this.playlists = [
      { id: 1, name: '全部曲库', isLibrary: true, songIds: INITIAL_SONGS.map((s) => s.id) },
      { id: 2, name: '客厅晚安歌单', isLibrary: false, songIds: [101, 102, 105] },
      { id: 3, name: '周末宅家氛围', isLibrary: false, songIds: [103, 104, 106] },
    ];
    this.nextPlaylistId = 10;
    this.accounts = [{ id: 'mi-10001', name: '机主小米账号 (188****8820)', loggedIn: true }];
    this.cloudPlayback = { state: 'playing', position: 54, mode: 'loop', songId: 101, playlistId: 2, deviceId: 'xiaoai-pro-living', accountId: 'mi-10001' };
    this.localPlayback = { state: 'stopped', position: 0, mode: 'order', songId: 103, playlistId: 3, deviceId: 'dlna-kef-lsx' };
  }

  private playbackPayload(isLocal: boolean) {
    const pb = isLocal ? this.localPlayback : this.cloudPlayback;
    const peer = isLocal ? this.cloudPlayback : this.localPlayback;
    const song = this.songs.find((s) => s.id === pb.songId) ?? this.songs[0] ?? null;
    const peerSong = this.songs.find((s) => s.id === peer.songId);
    return {
      ok: true, state: pb.state, position: pb.position, positionConfirmed: true, positionEstimated: false,
      positionSampledAtMs: Date.now(), positionSampleAgeMs: 45, duration: song?.duration ?? 240, mode: pb.mode,
      song: song ? { id: song.id, title: song.title, artist: song.artist } : null,
      playlistId: pb.playlistId, playlistName: this.playlists.find((p) => p.id === pb.playlistId)?.name ?? '',
      otherPlayback: peer.state === 'playing'
        ? { mode: isLocal ? 'cloud' : 'local', state: 'playing', songTitle: peerSong?.title, deviceId: peer.deviceId, accountId: peer.accountId }
        : null,
    };
  }

  private mutatePlayer(isLocal: boolean, cmd: string, body: Record<string, unknown>): Response {
    const pb = isLocal ? this.localPlayback : this.cloudPlayback;
    const peer = isLocal ? this.cloudPlayback : this.localPlayback;
    if ((cmd === 'play' || cmd === 'toggle') && peer.state === 'playing' && !body.confirmTakeover) {
      return errorResponse('另一播放方式正在播放，确认后将接管播放。', 409, {
        errorCode: 'OTHER_MODE_PLAYING',
        otherPlayback: { mode: isLocal ? 'cloud' : 'local', state: 'playing', deviceId: peer.deviceId },
      });
    }
    if (body.confirmTakeover && peer.state === 'playing') peer.state = 'paused';
    if (body.deviceId) pb.deviceId = String(body.deviceId);
    if (body.accountId) pb.accountId = String(body.accountId);
    if (cmd === 'play') {
      const pl = this.playlists.find((p) => p.id === Number(body.playlistId ?? pb.playlistId)) ?? this.playlists[0];
      pb.playlistId = pl.id;
      pb.songId = pl.songIds.includes(Number(body.songId)) ? Number(body.songId) : (pl.songIds[0] ?? 101);
      pb.position = 0; pb.state = 'playing';
      if (body.mode) pb.mode = body.mode as PlaybackState['mode'];
      return okResponse();
    }
    if (cmd === 'toggle') { pb.state = pb.state === 'playing' ? 'paused' : 'playing'; return okResponse(); }
    if (cmd === 'next' || cmd === 'previous') {
      const pl = this.playlists.find((p) => p.id === pb.playlistId) ?? this.playlists[0];
      const idx = Math.max(0, pl.songIds.indexOf(pb.songId));
      pb.songId = pl.songIds[(idx + (cmd === 'next' ? 1 : -1) + pl.songIds.length) % Math.max(1, pl.songIds.length)] ?? pb.songId;
      pb.position = 0; pb.state = 'playing';
      return okResponse();
    }
    if (cmd === 'seek') { pb.position = Math.max(0, Number(body.position ?? 0)); return okResponse({ seekPending: false, position: pb.position }); }
    if (cmd === 'mode') { if (body.mode) pb.mode = body.mode as PlaybackState['mode']; return okResponse(); }
    return errorResponse(`Unsupported player command: ${cmd}`, 404);
  }

  private addDemoAccount(id: string, name: string) {
    const acct = { id, name, loggedIn: true };
    if (!this.accounts.some((a) => a.id === id)) this.accounts.push(acct);
    return acct;
  }

  handle(req: DemoRequestContext): Response {
    if (req.method === 'POST' && req.path.startsWith('/api/player/')) {
      return this.mutatePlayer(false, req.path.slice('/api/player/'.length), req.bodyJson());
    }
    if (req.method === 'POST' && req.path.startsWith('/api/local/player/')) {
      return this.mutatePlayer(true, req.path.slice('/api/local/player/'.length), req.bodyJson());
    }
    const scan = { status: 'idle', scanned_files: this.songs.length, total_files: this.songs.length, local_song_count: this.songs.length, failed_files: 0 };
    return dispatchRoutes(req, {
      'GET /api/local/state': () => okResponse({ running: this.running, libraryPath: this.sources[0] ?? `${POOL_ROOT}/Music`, serverUrl: this.serverUrl, suggestedUrls: ['http://192.168.31.10:18123'], scan }),
      'POST /api/engine/start': () => { this.running = true; return okResponse(); },
      'POST /api/engine/stop': () => { this.running = false; return okResponse(); },
      'GET /api/cover': () => svgResponse(SONGLOFT_COVER_SVGS[Math.abs(Number(req.searchParams.get('songId') ?? '0') || 0) % SONGLOFT_COVER_SVGS.length]),
      'GET /api/accounts': () => okResponse({ accounts: this.accounts }),
      'POST /api/auth/qrcode': () => {
        const accountId = `mi-demo-${++this.seq}`;
        return okResponse({ accountId, loginUrl: `https://account.xiaomi.com/pass/serviceLogin?demo=${accountId}`, qrUrl: DEMO_QR_PNG });
      },
      'POST /api/auth/cancel': () => okResponse(),
      'POST /api/auth/poll': () => {
        const id = req.bodyJson<{ accountId?: string }>().accountId || `mi-demo-${this.seq}`;
        this.addDemoAccount(id, '书房小米账号 (Demo)');
        return okResponse({ state: 'success', message: '小米账号已绑定。' });
      },
      'POST /api/auth/password/start': () => {
        const b = req.bodyJson<{ account?: string; password?: string; flowId?: string }>();
        if (!String(b.account || '').trim() || !b.password) return errorResponse('请填写小米账号和密码', 400, { errorCode: 'LOGIN_INVALID_INPUT' });
        const flowId = b.flowId || `sl-pw-demo-${++this.seq}`;
        return okResponse({ status: 'twofa_required', flowId, channel: 'device_push', devices: ['Xiaomi 14 Pro (Demo)'], challengeSent: false, availableChannels: TWOFA_CHANNELS });
      },
      'POST /api/auth/password/captcha-refresh': () => okResponse({ flowId: req.bodyJson<{ flowId?: string }>().flowId || 'sl-pw-demo', captchaDataUrl: DEMO_QR_PNG }),
      'POST /api/auth/password/twofa-select': () => {
        const b = req.bodyJson<{ flowId?: string; channel?: string }>();
        const channel = b.channel || 'device_push';
        return okResponse({ status: 'twofa_required', flowId: b.flowId || 'sl-pw-demo', channel, maskedTarget: channel === 'phone' ? '188****8820' : '', devices: channel === 'device_push' ? ['Xiaomi 14 Pro (Demo)'] : [], challengeSent: true, resendCooldownSec: 30, availableChannels: TWOFA_CHANNELS });
      },
      'GET /api/auth/password/twofa-status': () => {
        const flowId = req.searchParams.get('flowId') || 'sl-pw-demo';
        const account = this.addDemoAccount(`mi-pw-${this.seq || 1}`, '密码验证账号 (Demo)');
        return okResponse({ flowId, channel: 'device_push', status: 'completed', error: null, account });
      },
      'POST /api/auth/password/verify': () => {
        const code = String(req.bodyJson<{ code?: string }>().code || '').trim();
        if (!/^\d{6}$/.test(code)) return errorResponse('请输入 6 位数字验证码', 400, { errorCode: 'LOGIN_2FA_WRONG' });
        return okResponse({ status: 'completed', account: this.addDemoAccount(`mi-pw-${this.seq || 1}`, '密码验证账号 (Demo)') });
      },
      'POST /api/auth/password/cancel': () => okResponse({ cancelled: true }),
      'POST /api/auth/import': () => {
        const b = req.bodyJson<{ curlText?: string; userId?: string; passToken?: string }>();
        const id = String(b.userId || '').trim() || String(b.curlText || '').match(/userId=(\d+)/)?.[1] || '';
        if (!id) return errorResponse('请提供包含 userId 和 passToken 的凭据', 400, { errorCode: 'IMPORT_INVALID' });
        return okResponse({ account: this.addDemoAccount(id, id.length > 4 ? `${id.slice(0, 2)}****${id.slice(-2)}` : id) });
      },
      'POST /api/auth/logout': () => {
        const accountId = String(req.bodyJson<{ accountId?: string }>().accountId || '').trim();
        if (!this.accounts.some((a) => a.id === accountId)) return errorResponse('账号不存在', 404, { errorCode: 'ACCOUNT_NOT_FOUND' });
        this.accounts = this.accounts.filter((a) => a.id !== accountId);
        if (this.cloudPlayback.accountId === accountId) { this.cloudPlayback.state = 'stopped'; this.cloudPlayback.accountId = undefined; }
        return okResponse({ accountId, loggedOut: true });
      },
      'GET /api/devices': () => okResponse({ devices: this.accounts.map((a) => ({ id: a.id === 'mi-10001' ? 'xiaoai-pro-living' : `xiaoai-${a.id}`, accountId: a.id, name: 'Xiaomi Sound Pro · 客厅' })) }),
      'GET /api/local/devices': () => okResponse({ devices: [{ id: 'dlna-kef-lsx', name: 'KEF LSX II · 书桌 Hi-Fi (DLNA)' }, { id: 'dlna-sonos-era', name: 'Sonos Era 300 · 卧室 (DLNA)' }] }),
      'GET /api/player': () => jsonResponse(this.playbackPayload(false)),
      'GET /api/local/player': () => jsonResponse(this.playbackPayload(true)),
      'GET /api/library/playlists': () => okResponse({ libraryId: 1, playlists: this.playlists.map((pl) => ({ id: pl.id, name: pl.name, count: pl.songIds.length, isLibrary: pl.isLibrary })) }),
      'GET /api/library/songs': () => {
        const pl = this.playlists.find((item) => item.id === Number(req.searchParams.get('playlistId') ?? '1'));
        const q = (req.searchParams.get('q') ?? '').trim().toLowerCase();
        const pool = req.searchParams.get('view') === 'candidates' && pl
          ? this.songs.filter((s) => !pl.songIds.includes(s.id))
          : pl ? (pl.songIds.map((id) => this.songs.find((s) => s.id === id)).filter(Boolean) as SongRecord[]) : [];
        const filtered = q ? pool.filter((s) => `${s.title} ${s.artist} ${s.album}`.toLowerCase().includes(q)) : pool;
        return okResponse({ songs: filtered, total: filtered.length });
      },
      'POST /api/library/playlists/create': () => {
        const b = req.bodyJson<{ name?: string; songIds?: number[] }>();
        const id = this.nextPlaylistId++;
        this.playlists.push({ id, name: String(b.name || '新建歌单').trim(), isLibrary: false, songIds: Array.isArray(b.songIds) ? b.songIds.map(Number) : [] });
        return okResponse({ id });
      },
      'POST /api/library/playlists/rename': () => {
        const b = req.bodyJson<{ playlistId?: number; name?: string }>();
        const pl = this.playlists.find((x) => x.id === Number(b.playlistId) && !x.isLibrary);
        if (!pl) return errorResponse('歌单不存在', 404);
        pl.name = String(b.name || pl.name).trim();
        return okResponse();
      },
      'POST /api/library/playlists/delete': () => {
        const id = Number(req.bodyJson<{ playlistId?: number }>().playlistId);
        this.playlists = this.playlists.filter((x) => x.isLibrary || x.id !== id);
        return okResponse();
      },
      'POST /api/library/songs/add': () => {
        const b = req.bodyJson<{ playlistId?: number; songIds?: number[] }>();
        const pl = this.playlists.find((x) => x.id === Number(b.playlistId));
        if (!pl) return errorResponse('歌单不存在', 404);
        for (const id of (b.songIds ?? []).map(Number)) if (!pl.songIds.includes(id)) pl.songIds.push(id);
        return okResponse();
      },
      'POST /api/library/songs/remove': () => {
        const b = req.bodyJson<{ playlistId?: number; songIds?: number[] }>();
        const pl = this.playlists.find((x) => x.id === Number(b.playlistId));
        if (!pl) return errorResponse('歌单不存在', 404);
        const rm = new Set((b.songIds ?? []).map(Number));
        pl.songIds = pl.songIds.filter((id) => !rm.has(id));
        return okResponse();
      },
      'POST /api/library/songs/move': () => {
        const b = req.bodyJson<{ playlistId?: number; songId?: number; beforeId?: number; afterId?: number; fromIndex?: number; toIndex?: number }>();
        const pl = this.playlists.find((x) => x.id === Number(b.playlistId));
        if (!pl) return errorResponse('歌单不存在', 404);
        if (b.songId !== undefined && (b.beforeId !== undefined || b.afterId !== undefined)) {
          const songId = Number(b.songId);
          const neighborId = Number(b.beforeId ?? b.afterId);
          const rest = pl.songIds.filter((id) => id !== songId);
          const idx = rest.indexOf(neighborId);
          if (idx >= 0) rest.splice(b.beforeId !== undefined ? idx : idx + 1, 0, songId);
          pl.songIds = rest;
        } else if (typeof b.fromIndex === 'number' && typeof b.toIndex === 'number') {
          const [item] = pl.songIds.splice(b.fromIndex, 1);
          if (item !== undefined) pl.songIds.splice(b.toIndex, 0, item);
        }
        return okResponse({ id: pl.id, playlistId: pl.id });
      },
      'GET /api/library/sources': () => okResponse({ sources: this.sources, includeVideo: this.includeVideo }),
      'POST /api/library/sources': () => {
        const b = req.bodyJson<{ sources?: string[]; includeVideo?: boolean }>();
        if (Array.isArray(b.sources)) this.sources = b.sources.map(String);
        this.includeVideo = Boolean(b.includeVideo);
        return okResponse();
      },
      'POST /api/library/scan': () => okResponse(),
      'GET /api/library/scan/progress': () => okResponse(scan),
      'GET /api/cloud/settings': () => okResponse({ serverUrl: this.serverUrl, suggestedUrls: ['http://192.168.31.10:18123'] }),
      'POST /api/settings': () => {
        const url = req.bodyJson<{ serverUrl?: string }>().serverUrl;
        if (url) this.serverUrl = String(url).trim();
        return okResponse();
      },
      'GET /api/storage/dirs': () => {
        const parent = normalizeDirectoryPath(req.searchParams.get('parent') || POOL_ROOT);
        if (!parent.startsWith(POOL_ROOT)) return errorResponse('目录超出数据池范围', 403, { errorCode: 'OUTSIDE_DATA_POOL' });
        const children = deriveImmediateChildDirectories(parent, this.directories).map((c) => c.path);
        return okResponse({ root: POOL_ROOT, directories: this.directories.includes(parent) ? [parent, ...children] : [] });
      },
      'POST /api/storage/dirs': () => {
        const b = req.bodyJson<{ parent?: string; name?: unknown }>();
        const parent = normalizeDirectoryPath(String(b.parent || POOL_ROOT));
        if (!parent.startsWith(POOL_ROOT)) return errorResponse('目录超出数据池范围', 403, { errorCode: 'OUTSIDE_DATA_POOL' });
        const check = validateDemoCreateSubfolder(parent, b.name, this.directories);
        if (!check.ok) return check.response;
        if (!this.directories.includes(check.nextPath)) this.directories = [check.nextPath, ...this.directories];
        const children = deriveImmediateChildDirectories(parent, this.directories).map((c) => c.path);
        return okResponse({ path: check.nextPath, directories: [parent, ...children] });
      },
    }, 'songloft') as Response;
  }
}
