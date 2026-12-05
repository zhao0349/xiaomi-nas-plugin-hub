import { useEffect, useState } from 'react';
import { AdaptivePicker } from '../../components/AdaptivePicker';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { post, readCover, useAction, useRead } from './client';

interface Device { id: string; accountId?: string; name: string }
interface Song { id: number; title: string; artist: string }
interface Playlist { id: number; name: string; count: number }
interface Player { state: string; song: Song | null; playlistName: string; error?: string }

const deviceKey = (device: Device) => device.accountId ? JSON.stringify([device.accountId, device.id]) : device.id;
const playbackLabels: Record<string, string> = { playing: '正在播放', paused: '已暂停', stopped: '已停止', idle: '待播放', buffering: '正在缓冲' };

function AlbumCover({ songId }: { songId?: number }) {
  const [src, setSrc] = useState('');
  useEffect(() => {
    if (!songId) return;
    const controller = new AbortController();
    // The host allows data images; a blob URL is blocked by its image policy.
    const reader = new FileReader();
    reader.onload = () => { if (!controller.signal.aborted) setSrc(String(reader.result)); };
    void readCover(songId, controller.signal).then(blob => {
      if (blob && !controller.signal.aborted) reader.readAsDataURL(blob);
    }).catch(() => { /* Keep the record placeholder if this track has no readable cover. */ });
    return () => { controller.abort(); reader.abort(); };
  }, [songId]);
  return src
    ? <img className="sl-artwork" src={src} alt="专辑封面" onError={() => setSrc('')} />
    : <div className="sl-artwork sl-disc" aria-hidden="true"><span /></div>;
}

export function SongloftLibrary({ local, revision, openSettings }: { local: boolean; revision: number; openSettings: () => void }) {
  const prefix = local ? 'local/' : '';
  const savedSpeaker = local ? 'xmhub-songloft-local-speaker' : 'xmhub-songloft-speaker';
  const [selectedDevice, setSelectedDevice] = useState(() => {
    try { return window.localStorage.getItem(savedSpeaker) || ''; } catch { return ''; }
  });
  const [selectedList, setSelectedList] = useState('');
  const [input, setInput] = useState('');
  const [query, setQuery] = useState('');
  const [offset, setOffset] = useState(0);
  const [changes, setChanges] = useState(0);
  const [discoveries, setDiscoveries] = useState(0);
  const devices = useRead<{ devices: Device[] }>(prefix + 'devices' + (local && discoveries ? '?refresh=1' : ''), revision + discoveries);
  const lists = useRead<{ playlists: Playlist[] }>(prefix + 'playlists', revision);
  const available = devices.data?.devices || [];
  const device = available.find(d => deviceKey(d) === selectedDevice) || available[0];
  const playlists = lists.data?.playlists || [];
  const playlist = playlists.find(p => String(p.id) === selectedList) || playlists[0];
  const songs = useRead<{ songs: Song[]; total: number }>(playlist ? prefix + 'songs?' + new URLSearchParams({
    playlistId: String(playlist.id), offset: String(offset), q: query,
  }) : null, revision);
  const target: Record<string, string> | undefined = device && { deviceId: device.id };
  if (target && device.accountId) target.accountId = device.accountId;
  const current = useRead<Player>(target ? prefix + 'player?' + new URLSearchParams(target) : null, revision + changes, 5500);
  const { busy, error, run } = useAction();
  const state = current.data?.state || '';
  const active = state === 'playing' || state === 'paused';
  const control = (command: string, body = {}) => {
    if (!target) return;
    void run(async () => { await post(prefix + 'player/' + command, { ...target, ...body }); setChanges(n => n + 1); });
  };
  const play = (songId?: number) => { if (playlist) control('play', { playlistId: playlist.id, songId }); };

  return <>
    <section className="sl-card sl-player">
      <div className="sl-heading"><h2>音箱播放</h2>
        {device && <span className="sl-badge">{playbackLabels[state] || state || '正在读取状态…'}</span>}
      </div>
      {local && <div className="sl-row"><p>NAS 通过局域网控制支持 DLNA 的音箱。</p>
        <button className="hg-btn hg-btn-sm" disabled={!devices.data && !devices.error}
          onClick={() => setDiscoveries(n => n + 1)}>重新查找音箱</button></div>}
      {devices.error && <p className="hg-modal-danger-box" role="alert">{devices.error}</p>}
      {!devices.data && !devices.error && <p role="status">{local ? '正在查找同一局域网中的 DLNA 音箱…' : '正在读取小爱音箱…'}</p>}
      {devices.data && !available.length && <div>
        {local ? <p>没有发现 DLNA 音箱。请确认音箱与 NAS 在同一局域网，并在小爱音箱 App 的设置里开启「DLNA 音乐播放」后重新查找。此选项取决于音箱型号和固件。</p>
          : <><p>未找到可用音箱。请确认已绑定音箱所属的小米账号，音箱在线后再刷新。</p>
            <button className="hg-btn" onClick={openSettings}>打开账号设置</button></>}
      </div>}
      {available.length > 0 && <AdaptivePicker variant="dual-line" label="播放到" sheetTitle={local ? '选择 DLNA 音箱' : '选择小爱音箱'}
        value={deviceKey(device)} disabled={busy} options={available.map(d => ({ value: deviceKey(d), label: d.name }))}
        onChange={value => { setSelectedDevice(value); try { window.localStorage.setItem(savedSpeaker, value); } catch { /* Optional host storage. */ } }} />}
      {device && <div className="sl-now">
        <AlbumCover key={current.data?.song?.id} songId={current.data?.song?.id} />
        <div><h3>{current.data?.song?.title || (current.error ? '无法读取播放状态' : current.data ? '当前没有播放歌曲' : '正在读取曲目…')}</h3>
          {current.data?.song?.artist && <p>{current.data.song.artist}</p>}
          {current.data?.playlistName && <p>歌单 · {current.data.playlistName}</p>}
        </div>
      </div>}
      {device && <div className="sl-row">
        <button className="hg-btn" disabled={busy || !active} onClick={() => control('toggle')}>
          <HyperGlassIcon name={state === 'paused' ? 'play' : 'pause'} size={16} />{state === 'paused' ? '继续播放' : '暂停'}</button>
        <button className="hg-btn" disabled={busy || !active} onClick={() => control('next')}>下一首</button>
      </div>}
      {(error || current.error || current.data?.error) && <p className="hg-modal-danger-box" role="alert">{error || current.error || current.data?.error}</p>}
    </section>
    <section className="sl-card">
      <div className="sl-heading"><h2>我的曲库</h2>
        <button className="hg-btn hg-btn-primary" disabled={busy || !device || !playlist || playlist.count === 0}
          onClick={() => play()}><HyperGlassIcon name="play" size={16} />播放歌单</button>
      </div>
      {lists.error && <p className="hg-modal-danger-box" role="alert">{lists.error}</p>}
      {!lists.data && !lists.error && <p role="status">正在读取歌单…</p>}
      {lists.data && playlists.length === 0 && <p>曲库中还没有歌单，请在设置中选择音乐目录并扫描。</p>}
      {playlist && <>
        <AdaptivePicker variant="dual-line" label="歌单" sheetTitle="选择歌单"
          value={String(playlist.id)} options={playlists.map(p => ({ value: String(p.id), label: p.name, description: `${p.count} 首歌曲` }))}
          onChange={value => { setSelectedList(value); setOffset(0); setQuery(''); setInput(''); }} />
        <form className="sl-row" onSubmit={e => { e.preventDefault(); setOffset(0); setQuery(input.trim()); }}>
          <input type="search" value={input} className="hg-input" aria-label="在当前歌单中搜索"
            placeholder="在当前歌单中搜索歌曲" onChange={e => { setInput(e.target.value); if (!e.target.value) { setQuery(''); setOffset(0); } }} />
          <button type="submit" className="hg-btn">搜索</button>
        </form>
        {songs.error && <p className="hg-modal-danger-box" role="alert">{songs.error}</p>}
        {!songs.data && !songs.error && <p role="status">正在读取歌曲…</p>}
        {songs.data?.songs.length === 0 && <p>{query ? '没有找到匹配的歌曲。' : '当前歌单中还没有歌曲。'}</p>}
        {songs.data && songs.data.songs.length > 0 && <ul className="sl-tracks">{songs.data.songs.map((song, i) => (
          <li key={song.id}>
            <span className="sl-number" aria-hidden="true">{offset + i + 1}</span>
            <div className="sl-song"><strong>{song.title}</strong>{song.artist && <small>{song.artist}</small>}</div>
            <button className="hg-btn hg-btn-sm" disabled={busy || !device} onClick={() => play(song.id)}
              aria-label={`从《${song.title}》开始播放`}><HyperGlassIcon name="play" size={16} /><span>播放</span></button>
          </li>))}</ul>}
        {songs.data && (offset > 0 || songs.data.total > 50) && <div className="sl-row sl-pages">
          <button className="hg-btn" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 50))}>上一页</button>
          <span>第 {Math.floor(offset / 50) + 1} / {Math.max(1, Math.ceil(songs.data.total / 50))} 页</span>
          <button className="hg-btn" disabled={offset + 50 >= songs.data.total} onClick={() => setOffset(offset + 50)}>下一页</button>
        </div>}
      </>}
    </section>
  </>;
}
