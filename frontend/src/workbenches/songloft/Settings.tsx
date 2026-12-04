import { useEffect, useState } from 'react';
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
    title="选择曲库目录" onClose={close} footer={<>
      <button type="button" className="hg-btn" onClick={close}>取消</button>
      <button type="button" className="hg-btn hg-btn-primary" disabled={!parent || !data}
        onClick={() => onSelect(parent)}>使用当前目录</button>
    </>}>
    <div className="sl-row">
      {trail.length > 0 && <button className="hg-btn hg-btn-sm" type="button"
        onClick={() => setTrail(trail.slice(0, -1))}>上一级</button>}
      <strong className="sl-path">{parent || 'NAS 存储空间'}</strong>
    </div>
    {error && <div role="alert" className="hg-modal-danger-box">{error} <button className="hg-btn hg-btn-sm"
      onClick={() => setRevision(r => r + 1)}>重试</button></div>}
    {!error && !data && <p role="status">正在读取目录…</p>}
    {children?.length === 0 && <p>{parent ? '此目录下没有子文件夹。' : '未找到可用的曲库目录，请检查存储空间。'}</p>}
    {children?.map(path => <button type="button" className="sl-directory" key={path}
      onClick={() => setTrail([...trail, path])}>{parent ? path.split('/').pop() : path}<span aria-hidden> ›</span></button>)}
  </HyperGlassModal>;
}

export function SongloftSettings({ state, local, revision, refresh, openMusic }: {
  state: EngineState; local: boolean; revision: number; refresh: () => void; openMusic: () => void;
}) {
  const [libraryPath, setLibraryPath] = useState(state.libraryPath || '');
  const suggestedAddress = state.serverUrl || state.suggestedUrls?.[0] || '';
  const [serverUrl, setServerUrl] = useState(suggestedAddress);
  const [browsing, setBrowsing] = useState(false);
  const [notice, setNotice] = useState('');
  const { busy, error, run } = useAction();
  useEffect(() => setLibraryPath(state.libraryPath || ''), [state.libraryPath]);
  useEffect(() => setServerUrl(suggestedAddress), [suggestedAddress]);
  const change = (path: string, body: unknown, message: string) => {
    setNotice('');
    void run(async () => { await post(path, body); setNotice(message); refresh(); });
  };
  const scan = state.scan;
  const scanSteps: Record<string, string> = {
    scanning: '正在扫描曲库', importing: '正在导入歌曲', splitting_cue: '正在处理曲目索引',
    creating_playlists: '正在整理歌单', cancelling: '正在取消扫描',
  };
  const scanStep = scan && scanSteps[scan.status];
  return <>
    <section className="sl-card">
      <div className="sl-heading">
        <div><h2>音乐引擎</h2><p>Songloft · {state.running ? '运行中' : '已停止'}</p></div>
        <button type="button" disabled={busy} className="hg-btn" onClick={() => change(
          state.running ? 'engine/stop' : 'engine/start', {}, state.running ? '已停止音乐引擎。' : '已启动音乐引擎。'
        )}>{state.running ? '停止引擎' : '启动引擎'}</button>
      </div>
      {state.engineError && <p role="alert" className="hg-modal-danger-box">{state.engineError}</p>}
    </section>
    <section className="sl-card">
      <h2>{local ? '曲库目录' : '曲库与播放地址'}</h2>
      <form className="sl-form" onSubmit={e => {
        e.preventDefault();
        if (local) change('local/settings', { libraryPath }, '已保存曲库。');
        else change('settings', { libraryPath, serverUrl: serverUrl.trim() }, '已保存设置。');
      }}>
        <label className="sl-field" htmlFor="songloft-folder">曲库目录</label>
        <div className="sl-row">
          <input id="songloft-folder" className="hg-input" required value={libraryPath}
            placeholder="选择存放歌曲的文件夹" onChange={e => setLibraryPath(e.target.value)} />
          <button type="button" id="songloft-browse" className="hg-btn" onClick={() => setBrowsing(true)}>浏览</button>
        </div>
        {!local && <><label className="sl-field" htmlFor="songloft-address">音箱可访问的 NAS 地址</label>
        <input id="songloft-address" className="hg-input" type="url" required autoCapitalize="none" spellCheck={false}
          value={serverUrl} list="songloft-addresses" onChange={e => setServerUrl(e.target.value)}
          placeholder="http://192.168.1.20:18126" />
        <datalist id="songloft-addresses">{state.suggestedUrls?.map(url => <option key={url} value={url} />)}</datalist>
        <p>请选择与音箱在同一局域网的 NAS 地址。播放指令经过小米云，音箱通过此地址从 NAS 读取歌曲。</p></>}
        <div className="sl-row">
          <button type="submit" className="hg-btn hg-btn-primary" disabled={busy || !state.running || !libraryPath || (!local && !serverUrl)}>保存设置</button>
          {state.running && state.libraryPath && <button type="button" className="hg-btn" disabled={busy || Boolean(scanStep)}
            onClick={() => change('scan', {}, '已提交曲库扫描。')}>重新扫描</button>}
        </div>
        {state.running && scan && state.libraryPath && <p role="status">{scan.status === 'failed'
          ? `曲库扫描失败。${scan.error || '请确认目录可读取后重试。'}`
          : scanStep ? `${scanStep} · ${scan.scanned_files || 0} / ${scan.total_files || 0}`
          : `曲库已收录 ${scan.local_song_count || 0} 首歌曲`}</p>}
      </form>
      {error && <p role="alert" className="hg-modal-danger-box">{error}</p>}
      {notice && !error && <p role="status">{notice}</p>}
    </section>
    {state.running && !local && <SongloftAccounts revision={revision} openMusic={openMusic} />}
    {state.running && local && state.libraryPath && <div><button className="hg-btn hg-btn-primary" onClick={openMusic}>去点歌</button></div>}
    {browsing && <FolderPicker close={() => setBrowsing(false)} onSelect={path => { setLibraryPath(path); setBrowsing(false); }} />}
  </>;
}
