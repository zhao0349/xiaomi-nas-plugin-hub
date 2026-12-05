import { useEffect, useState } from 'react';
import { SegmentedControl } from '../components/SegmentedControl';
import { SongloftSettings } from './songloft/Settings';
import { SongloftLibrary } from './songloft/Library';
import { useRead, type EngineState } from './songloft/client';
import './songloft/songloft.css';

export function SongloftWorkbench() {
  const [local, setLocal] = useState(() => {
    try { return localStorage.getItem('xmhub-songloft-mode') === 'local'; } catch { return false; }
  });
  const [revision, setRevision] = useState(0);
  const [selected, setSelected] = useState('');
  const refresh = () => setRevision((r) => r + 1);
  const { data: state, error } = useRead<EngineState>(local ? 'local/state' : 'state', revision, 8000);
  const ready = Boolean(state?.running && state.libraryPath && (local || state.serverUrl));
  const tab = selected || (state ? (ready ? 'music' : 'settings') : '');
  useEffect(() => {
    if (state && !selected) setSelected(ready ? 'music' : 'settings');
  }, [state, selected, ready]);

  return <div className="sl-workbench">
    <div className="sl-toolbar">
      <SegmentedControl options={[{ id: 'music', label: '点歌' }, { id: 'settings', label: '设置' }]}
        value={tab} onChange={setSelected} ariaLabel="点歌台页面" />
      <button type="button" className="hg-btn hg-btn-sm" onClick={refresh}>刷新</button>
    </div>
    <div className="sl-row">
      <span className="sl-field">播放方式</span>
      <SegmentedControl role="radiogroup" ariaLabel="播放方式" options={[
        { id: 'cloud', label: '小米云' }, { id: 'local', label: '局域网（DLNA）' },
      ]} value={local ? 'local' : 'cloud'} onChange={id => {
        setLocal(id === 'local');
        try { localStorage.setItem('xmhub-songloft-mode', id); } catch { /* Optional host storage. */ }
      }} />
    </div>
    {error && <p role="alert" className="hg-modal-danger-box">{error}</p>}
    {!state ? !error && <section className="sl-card sl-loading" aria-busy="true">
      <p role="status">正在读取点歌台状态…</p>
    </section> : tab === 'settings' ? (
      <SongloftSettings state={state} local={local}
        revision={revision} refresh={refresh} openMusic={() => setSelected('music')} />
    ) : ready ? <SongloftLibrary key={local ? 'local' : 'cloud'} local={local} revision={revision} openSettings={() => setSelected('settings')} />
      : <section className="sl-card"><h2>{local ? '先设置曲库' : '先设置曲库和播放地址'}</h2>
          <p>{local ? '启动音乐引擎，选择存放歌曲的目录，即可在同一局域网中查找 DLNA 音箱。' : '启动音乐引擎，选择存放歌曲的目录，再绑定音箱使用的小米账号。'}</p>
          <button type="button" className="hg-btn hg-btn-primary" onClick={() => setSelected('settings')}>打开设置</button>
        </section>}
  </div>;
}
