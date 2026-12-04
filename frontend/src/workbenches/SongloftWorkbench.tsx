import { useEffect, useState } from 'react';
import { SegmentedControl } from '../components/SegmentedControl';
import { SongloftSettings } from './songloft/Settings';
import { SongloftLibrary } from './songloft/Library';
import { useRead, type EngineState } from './songloft/client';
import './songloft/songloft.css';

export function SongloftWorkbench() {
  const [revision, setRevision] = useState(0);
  const [selected, setSelected] = useState('');
  const refresh = () => setRevision((r) => r + 1);
  const { data: state, error } = useRead<EngineState>('state', revision, 8000);
  const ready = Boolean(state?.running && state.libraryPath && state.serverUrl);
  const tab = selected || (ready ? 'music' : 'settings');
  useEffect(() => {
    if (state && !selected) setSelected(ready ? 'music' : 'settings');
  }, [state, selected, ready]);

  return <div className="sl-workbench">
    <div className="sl-toolbar">
      <SegmentedControl options={[{ id: 'music', label: '点歌' }, { id: 'settings', label: '设置' }]}
        value={tab} onChange={setSelected} ariaLabel="点歌台页面" />
      <button type="button" className="hg-btn hg-btn-sm" onClick={refresh}>刷新</button>
    </div>
    {error && <p role="alert" className="hg-modal-danger-box">{error}</p>}
    {!state ? !error && <p role="status">正在读取点歌台状态…</p> : tab === 'settings' ? (
      <SongloftSettings state={state}
        revision={revision} refresh={refresh} openMusic={() => setSelected('music')} />
    ) : ready ? <SongloftLibrary revision={revision} openSettings={() => setSelected('settings')} />
      : <section className="sl-card"><h2>先设置曲库和播放地址</h2>
          <p>启动音乐引擎，选择存放歌曲的目录，再绑定音箱使用的小米账号。</p>
          <button type="button" className="hg-btn hg-btn-primary" onClick={() => setSelected('settings')}>打开设置</button>
        </section>}
  </div>;
}
