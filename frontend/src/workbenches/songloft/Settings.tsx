import { useEffect, useRef, useState } from 'react';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { post, useAction, useRead, type EngineState } from './client';
import { SongloftAccounts } from './accounts';

function FolderPicker({ onSelect, close }: { onSelect: (path: string) => void; close: () => void }) {
  const [trail, setTrail] = useState<string[]>([]);
  const [revision, setRevision] = useState(0);
  const parent = trail[trail.length - 1] || '';
  const { data, error } = useRead<{ directories: string[] }>('storage/dirs?parent=' + encodeURIComponent(parent), revision);
  const children = data?.directories.filter(path => path !== parent);
  return <HyperGlassModal isOpen modalId="songloft-folders" triggerElementId="songloft-browse"
    title="选择音乐源文件夹" onClose={close} footer={<>
      <button type="button" className="hg-btn" onClick={close}>取消</button>
      <button type="button" className="hg-btn hg-btn-primary" disabled={!parent || !data}
        onClick={() => onSelect(parent)}>添加此文件夹</button>
    </>}>
    <div className="sl-row">
      {trail.length > 0 && <button className="hg-btn hg-btn-sm" type="button"
        onClick={() => setTrail(trail.slice(0, -1))}>上一级</button>}
      <strong className="sl-path">{parent || 'NAS 存储空间'}</strong>
    </div>
    {error && <div role="alert" className="hg-modal-danger-box">{error} <button type="button" className="hg-btn hg-btn-sm"
      onClick={() => setRevision(r => r + 1)}>重试</button></div>}
    {!error && !data && <p role="status">正在读取目录…</p>}
    {children?.length === 0 && <p>{parent ? '此目录下没有子文件夹。' : '未找到可用的曲库目录，请检查存储空间。'}</p>}
    {children?.map(path => <button type="button" className="sl-directory" key={path}
      onClick={() => setTrail([...trail, path])}>
      <span className="sl-directory-name">{parent ? path.split('/').pop() : path}</span>
      <span className="sl-directory-chevron" aria-hidden="true">›</span>
    </button>)}
  </HyperGlassModal>;
}

interface Sources { sources: string[]; includeVideo: boolean }
interface ScanProgress { status: string; scanned_files?: number; total_files?: number; local_song_count?: number; error?: string }

function MusicSources({ config, revision, refresh }: { config: Sources; revision: number; refresh: () => void }) {
  const [folders, setFolders] = useState(config.sources);
  const [video, setVideo] = useState(config.includeVideo);
  const [path, setPath] = useState('');
  const [browsing, setBrowsing] = useState(false);
  const [notice, setNotice] = useState('');
  const { busy, error, run } = useAction();
  const configKey = JSON.stringify({ sources: config.sources, includeVideo: config.includeVideo });
  useEffect(() => {
    setFolders(config.sources);
    setVideo(config.includeVideo);
  }, [configKey]); // eslint-disable-line react-hooks/exhaustive-deps
  const scan = useRead<ScanProgress>('library/scan/progress', revision, 4500);
  const scanning = ['scanning','importing','splitting_cue','creating_playlists','cancelling'].includes(scan.data?.status || '');
  const changed = video !== config.includeVideo || JSON.stringify(folders) !== JSON.stringify(config.sources);
  const add = (value: string) => {
    if (busy) return;
    const newPath = value.trim().replace(/\/+$/, '');
    if (!newPath) return;
    setNotice(folders.includes(newPath) ? '该文件夹已在列表中。' : '');
    if (!folders.includes(newPath)) setFolders([...folders, newPath]);
    setPath(''); setBrowsing(false);
  };
  const save = () => void run(async () => {
    setNotice('');
    const saved = await post<Partial<Sources>>('library/sources', { sources: folders, includeVideo: video });
    if (Array.isArray(saved?.sources)) {
      setFolders(saved.sources);
    }
    if (typeof saved?.includeVideo === 'boolean') {
      setVideo(saved.includeVideo);
    }
    setNotice('音乐源已保存。');
    refresh();
  });
  return <section className="sl-card">
    <div className="sl-heading"><h2>媒体库设置</h2><span className="sl-source-count">{folders.length} 个音乐源</span></div>
    <p>小米云和 DLNA 共用曲库、歌单和音乐引擎。扫描以下文件夹及子目录发现的音乐会加入同一曲库。</p>
    {folders.length > 0 && <ul className="sl-sources">{folders.map(folder => <li key={folder}>
      <span className="sl-source-path">{folder}</span><button type="button" className="hg-btn hg-btn-sm" disabled={busy} aria-label={'移除音乐源 ' + folder} onClick={() => { setNotice(''); setFolders(folders.filter(p => p !== folder)); }}>移除</button>
    </li>)}</ul>}
    <form className="sl-row" onSubmit={e => { e.preventDefault(); if (!busy) add(path); }}>
      <input className="hg-input" aria-label="音乐源文件夹路径" placeholder="输入文件夹路径，或浏览 NAS" value={path} disabled={busy} onChange={e => setPath(e.target.value)} />
      <button className="hg-btn" type="button" id="songloft-browse" disabled={busy} onClick={() => setBrowsing(true)}>浏览</button>
      {path.trim() && <button type="submit" className="hg-btn" disabled={busy}>添加</button>}
    </form>
    <label className="sl-video-setting"><span><strong>收录视频音轨</strong><small>将音乐源中带音轨的视频加入曲库，通过音箱播放声音。</small></span>
      <input type="checkbox" role="switch" checked={video} disabled={busy} onChange={e => { setNotice(''); setVideo(e.target.checked); }} /></label>
    <div className="sl-row"><button className="hg-btn hg-btn-primary" type="button" disabled={busy || !changed}
      onClick={save}>保存音乐源</button>
      <button className="hg-btn" type="button" disabled={busy || scanning || !config.sources.length || changed} onClick={() => void run(async () => { setNotice(''); await post('library/scan', {}); setNotice('已提交扫描。'); refresh(); })}>重新扫描</button></div>
    {(error || scan.error || scan.data?.error) && <p role="alert" className="hg-modal-danger-box">{error || scan.error || scan.data?.error}</p>}
    {notice && !error && <p role="status">{notice}</p>}
    {scan.data && <p role="status">{scanning ? `正在扫描 · ${scan.data.scanned_files || 0} / ${scan.data.total_files || 0}` : `曲库共 ${scan.data.local_song_count || 0} 首`}</p>}
    {browsing && <FolderPicker close={() => setBrowsing(false)} onSelect={add} />}
  </section>;
}

function CloudSettings({ revision, refresh, refreshDevices }: { revision: number; refresh: () => void; refreshDevices: () => void }) {
  const address = useRead<{ serverUrl: string; suggestedUrls: string[] }>('cloud/settings', revision);
  const savedUrl = address.data?.serverUrl || address.data?.suggestedUrls?.[0] || '';
  const [serverUrl, setServerUrl] = useState(savedUrl);
  const [notice, setNotice] = useState('');
  const { busy, error, run } = useAction();
  useEffect(() => setServerUrl(savedUrl), [savedUrl]);
  return <>
    <SongloftAccounts revision={revision} onBound={refreshDevices} />
    <div className="sl-form"><h3>NAS 播放地址</h3>
      <p>小米云向音箱发送播放指令，音箱通过这个局域网地址读取 NAS 上的歌曲。</p>
      {address.data && <form className="sl-form" onSubmit={e => {
        e.preventDefault();
        if (busy || !serverUrl.trim()) return;
        void run(async () => {
          setNotice('');
          await post('settings', { serverUrl: serverUrl.trim() });
          setNotice('已保存播放地址。');
          refresh();
        });
      }}>
        <label className="sl-field" htmlFor="songloft-address">音箱可访问的 NAS 地址</label>
        <input id="songloft-address" className="hg-input" type="url" required autoCapitalize="none" spellCheck={false}
          value={serverUrl} disabled={busy} list="songloft-addresses" onChange={e => setServerUrl(e.target.value)} placeholder="http://192.168.1.20:18126" />
        <datalist id="songloft-addresses">{address.data.suggestedUrls.map(url => <option key={url} value={url} />)}</datalist>
        <div><button type="submit" className="hg-btn" disabled={busy || !serverUrl.trim()}>保存播放地址</button></div>
      </form>}
      {!address.data && !address.error && <p role="status">正在读取 NAS 播放地址…</p>}
      {(error || address.error) && <p role="alert" className="hg-modal-danger-box">{error || address.error}</p>}
      {notice && !error && <p role="status">{notice}</p>}
    </div>
  </>;
}

export function SongloftSettings({ state, mode, accountSetup, revision, refresh, refreshDevices, openMusic }: {
  state: EngineState; mode: 'cloud' | 'local'; accountSetup: boolean; revision: number; refresh: () => void; refreshDevices: () => void; openMusic: () => void;
}) {
  const [cloudOpen, setCloudOpen] = useState(accountSetup);
  const cloudSection = useRef<HTMLElement>(null);
  useEffect(() => { if (accountSetup) cloudSection.current?.scrollIntoView({ block: 'start' }); }, [accountSetup]);
  const sources = useRead<Sources>(state.running ? 'library/sources' : null, revision);
  const { busy, error, run } = useAction();
  return <>
    {state.running && (sources.data ? <MusicSources config={sources.data} revision={revision} refresh={refresh} />
      : <section className="sl-card sl-loading"><p role={sources.error ? 'alert' : 'status'}>{sources.error || '正在读取音乐源…'}</p></section>)}
    <section className="sl-card"><div className="sl-heading">
      <div><h2>音乐引擎</h2><p>Songloft · {state.running ? '运行中' : '已停止'}</p></div>
      <button type="button" disabled={busy} className="hg-btn" onClick={() => void run(async () => {
        await post(state.running ? 'engine/stop' : 'engine/start'); refresh(); refreshDevices();
      })}>{state.running ? '停止引擎' : '启动引擎'}</button>
    </div>
    {(error || state.engineError) && <p role="alert" className="hg-modal-danger-box">{error || state.engineError}</p>}</section>
    {state.running && <section className="sl-card" ref={cloudSection}>
      <div className="sl-heading"><div><h2>小米云播放设置</h2><p>小米账号与 NAS 播放地址</p></div>
        <button className="hg-btn" type="button" aria-controls="sl-cloud-options" aria-expanded={cloudOpen}
          onClick={() => setCloudOpen(!cloudOpen)}>{cloudOpen ? '收起' : '展开'}</button></div>
      <div id="sl-cloud-options" className="sl-form" hidden={!cloudOpen}>{cloudOpen && <CloudSettings revision={revision} refresh={refresh} refreshDevices={refreshDevices} />}</div>
    </section>}
    <div><button type="button" className="hg-btn" onClick={openMusic}>{mode === 'local' ? '返回DLNA播放' : '返回小米云播放'}</button></div>
  </>;
}
