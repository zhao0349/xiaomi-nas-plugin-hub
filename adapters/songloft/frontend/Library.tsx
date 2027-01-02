import { useEffect, useState } from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import { LibraryManager, type Playlists } from './LibraryManager';
import { resolveSelectedPlaylist } from './libraryState';
import { TransportControls, type OtherPlayback, type PlayMode } from './TransportControls';
import { readCover, useRead, type SongloftDeviceList } from './client';
import { usePlayback } from './usePlayback';

type Device = SongloftDeviceList['devices'][number];

const deviceKey = (device: Device) => device.accountId ? JSON.stringify([device.accountId, device.id]) : device.id;
const speakerStorage = { cloud: 'xmhub-songloft-speaker', local: 'xmhub-songloft-local-speaker' };

function belongsToAccount(key: string | null, accountId: string) {
  if (!key) return false;
  try {
    const parts: unknown = JSON.parse(key);
    return Array.isArray(parts) && parts[0] === accountId;
  } catch { return false; }
}

export function useSongloftSpeakers() {
  const [speakers, setSpeakers] = useState(() => {
    try { return { cloud: localStorage.getItem(speakerStorage.cloud), local: localStorage.getItem(speakerStorage.local) }; }
    catch { return { cloud: null, local: null }; }
  });
  const select = (mode: 'cloud' | 'local', key: string) => {
    setSpeakers(prev => ({ ...prev, [mode]: key }));
    try { localStorage.setItem(speakerStorage[mode], key); } catch { /* Storage is optional. */ }
  };
  const removeAccount = (accountId: string) => {
    setSpeakers(prev => belongsToAccount(prev.cloud, accountId) ? { ...prev, cloud: null } : prev);
    try {
      if (belongsToAccount(localStorage.getItem(speakerStorage.cloud), accountId)) {
        localStorage.removeItem(speakerStorage.cloud);
      }
    } catch { /* Storage is optional. */ }
  };
  return { ...speakers, select, removeAccount };
}

const playbackLabels: Record<string, string> = { playing: '正在播放', paused: '已暂停', stopped: '已停止', idle: '待播放', buffering: '正在缓冲' };
const otherModeSummary = (other: OtherPlayback) =>
  `该音箱当前正通过${other.mode === 'cloud' ? '小米云' : ' DLNA '}播放${other.songTitle ? `《${other.songTitle}》` : ''}`;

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

export function SongloftLibrary({ local, visible, revision, deviceRevision, speakers, openSettings, refresh, switchMode }: {
  local: boolean; visible: boolean; revision: number; deviceRevision: number; speakers: ReturnType<typeof useSongloftSpeakers>;
  openSettings: () => void; refresh: () => void; switchMode: (mode: 'cloud' | 'local') => void;
}) {
  const prefix = local ? 'local/' : '';
  const output = local ? 'local' : 'cloud';
  const [playlistId, setPlaylistId] = useState<number | null>(null);
  const [choices, setChoices] = useState<{ cloud: PlayMode; local: PlayMode }>({ cloud: 'order', local: 'order' });
  const setChoice = (choice: PlayMode) => setChoices(previous => ({ ...previous, [output]: choice }));
  const [discoveries, setDiscoveries] = useState(0);
  const devices = useRead<SongloftDeviceList>(visible ? prefix + 'devices' + (local && discoveries ? '?refresh=1' : '') : null, deviceRevision + (local ? discoveries : 0));
  const lists = useRead<Playlists>('library/playlists', revision);
  const selectedList = resolveSelectedPlaylist(lists.data, playlistId);
  const available = devices.data?.devices || [];
  const device = available.find(d => deviceKey(d) === speakers[output]) || available[0];
  const target: Record<string, string> | undefined = device && { deviceId: device.id };
  if (target && device.accountId) target.accountId = device.accountId;
  const current = usePlayback(target ? prefix + 'player?' + new URLSearchParams(target) : null, revision);
  const busy = Boolean(current.pending);
  const playing = current.data;
  const other = playing?.otherPlayback;
  const openOtherMode = (targetOther: OtherPlayback) => {
    const nextKey = targetOther.mode === 'cloud' && targetOther.accountId && targetOther.deviceId
      ? JSON.stringify([targetOther.accountId, targetOther.deviceId])
      : targetOther.mode === 'local' && targetOther.deviceId ? targetOther.deviceId : '';
    if (nextKey) speakers.select(targetOther.mode, nextKey);
    switchMode(targetOther.mode);
  };
  const active = playing?.state === 'playing' || playing?.state === 'paused';
  const awaitingConfirmation = performance.now() < current.confirmationUntil;
  const mode = (active ? playing?.mode : null) || choices[output];
  const control = async (command: string, body: Record<string, unknown> = {}) => {
    if (!target) return false;
    if (command === 'mode' && !active) { setChoice(body.mode as PlayMode); return true; }
    const accepted = await current.send(command, { ...target, ...body });
    if (accepted && command === 'mode') setChoice(body.mode as PlayMode);
    return accepted;
  };
  const play = (id: number, songId?: number) => { void control('play', { playlistId: id, songId, mode }); };
  const pendingLabels: Record<string, string> = {
    play: '正在点播…', next: '正在切到下一首…', previous: '正在切到上一首…', seek: '正在定位…', mode: '正在切换播放模式…',
    toggle: playing?.state === 'playing' ? '正在暂停…' : '正在继续播放…',
  };
  const statusLabel = current.pending ? pendingLabels[current.pending.name]
    : current.readError ? '音箱状态待刷新'
    : active && !playing?.seekPending && playing?.positionConfirmed === false && (awaitingConfirmation || !playing.positionEstimated) ? '等待音箱确认'
    : playbackLabels[playing?.state || ''] || '正在读取状态…';
  return <>
    <section className="sl-card sl-player">
      <div className="sl-output"><div className="sl-output-selector">
        {available.length > 0 && <AdaptivePicker variant="dual-line" label="播放到" sheetTitle={local ? '选择 DLNA 音箱' : '选择小爱音箱'}
          value={deviceKey(device)} disabled={busy} options={available.map(d => ({ value: deviceKey(d), label: d.name }))}
          onChange={value => {
            const matched = available.find(d => deviceKey(d) === value);
            if (!matched) return;
            speakers.select(output, deviceKey(matched));
          }} />}
      </div>
      {local && <button className="hg-btn hg-btn-sm" disabled={!devices.data && !devices.error} onClick={() => setDiscoveries(n => n + 1)}>重新查找音箱</button>}</div>
      {devices.error && <p role="alert" className="hg-modal-danger-box">{devices.error}</p>}
      {!devices.data && !devices.error && <p role="status">{local ? '正在查找局域网音箱…' : '正在读取小爱音箱…'}</p>}
      {devices.data && !available.length && <div>
        <p>{local ? '没有发现 DLNA 音箱。请确认音箱与 NAS 在同一局域网，并在音箱设置中开启 DLNA 音乐播放。' : '未找到音箱。请确认已绑定音箱所属的小米账号，音箱在线后再刷新。'}</p>
        {!local && <button className="hg-btn" onClick={openSettings}>打开账号设置</button>}
      </div>}
      {device && <div className="sl-deck">
        <AlbumCover key={playing?.song?.id} songId={playing?.song?.id} />
        <div className="sl-deck-body">
          <div className="sl-metadata"><span className="sl-play-state" role="status">{statusLabel}</span>
            <h2>{playing?.song?.title || (current.readError ? '无法读取播放状态' : playing ? '尚未选曲' : '正在读取曲目…')}</h2>
            {(playing?.song?.artist || playing?.playlistName) && <p>{[playing.song?.artist, playing.playlistName].filter(Boolean).join(' · ')}</p>}
          </div>
          <TransportControls playback={playing} mode={mode} pending={current.pending} clock={current.clock} readFailed={Boolean(current.readError)}
            canStart={Boolean(selectedList?.count)}
            start={() => { if (selectedList?.count) play(selectedList.id); }} control={control} />
        </div>
      </div>}
      {other && playing?.state !== 'playing' && <div className="sl-other-mode-hint" role="status">
        <span>{otherModeSummary(other)}</span>
        <button type="button" className="hg-btn hg-btn-sm" disabled={busy} onClick={() => openOtherMode(other)}>
          {other.mode === 'cloud' ? '去小米云查看' : '去 DLNA 查看'}
        </button>
      </div>}
      {(current.commandError || current.readError || playing?.error) && <p role="alert" className="hg-modal-danger-box">{current.commandError || current.readError || playing?.error}</p>}
    </section>
    <LibraryManager revision={revision} onChanged={refresh} current={selectedList} data={lists.data} error={lists.error}
      onSelectPlaylist={setPlaylistId} onPlay={play} canPlay={Boolean(device) && !busy}
      playback={playing} onToggle={() => { void control('toggle'); }}
      toggling={current.pending?.name === 'toggle'}
      starting={current.pending?.name === 'play' ? current.pending.body : undefined} />
    {current.takeoverPrompt && (() => {
      const promptOther = current.takeoverPrompt.otherPlayback;
      return <HyperGlassModal isOpen modalId="sl-takeover-confirm" title="切换播放方式"
        closeDisabled={busy} onClose={current.dismissTakeover}
        footer={<>
          <button type="button" className="hg-btn" disabled={busy} onClick={current.dismissTakeover}>取消</button>
          <button type="button" className="hg-btn hg-btn-primary" disabled={busy} onClick={() => { void current.confirmTakeover(); }}>
            {busy ? '正在切换…' : '切换并接管'}
          </button>
        </>}>
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          <p style={{ margin: 0 }}>{otherModeSummary(promptOther)}。继续操作将切换为{local ? ' DLNA 播放' : '小米云播放'}并退出原有播放队列。</p>
          {current.takeoverError ? (
            <div role="alert" className="hg-modal-danger-box" data-testid="sl-takeover-error">
              {current.takeoverError}
            </div>
          ) : null}
        </div>
      </HyperGlassModal>;
    })()}
  </>;
}
