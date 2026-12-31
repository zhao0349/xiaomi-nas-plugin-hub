import { useContext, useEffect, useRef, useState } from 'react';
import {
  SegmentedControl,
  SegmentedTabPanel,
  segmentedPanelId,
  segmentedTabId,
} from '../components/SegmentedControl';
import { SongloftSettings } from './songloft/Settings';
import { SongloftLibrary, useSongloftSpeakers } from './songloft/Library';
import { createSongloftReads, removeAccountFromReads, SongloftReads, useRead, type EngineState } from './songloft/client';
import './songloft/songloft.css';

type Mode = 'cloud' | 'local';
type Page = Mode | 'settings';

export function SongloftWorkbench() {
  const [cache] = useState(createSongloftReads);
  useEffect(() => () => { cache.forEach(entry => entry.pending?.controller.abort()); cache.clear(); }, [cache]);
  return <SongloftReads.Provider value={cache}><SongloftPages /></SongloftReads.Provider>;
}

function SongloftPages() {
  const cache = useContext(SongloftReads)!;
  const [lastMode, setLastMode] = useState<Mode | null>(() => {
    try {
      const saved = localStorage.getItem('xmhub-songloft-mode');
      return saved === 'local' || saved === 'cloud' ? saved : null;
    } catch { return null; }
  });
  const [page, setPage] = useState<Page | null>(null);
  const [accountSetup, setAccountSetup] = useState(false);
  const [revision, setRevision] = useState(0);
  const [deviceRevision, setDeviceRevision] = useState(0);
  const refreshDevices = () => setDeviceRevision(n => n + 1);
  const refresh = () => setRevision(r => r + 1);
  const { data: state, error } = useRead<EngineState>('local/state', revision, 8000);
  const mode = lastMode || 'cloud';
  const selected = page || (!lastMode && state && (!state.running || !state.libraryPath) ? 'settings' : mode);
  const musicVisible = selected !== 'settings' && (state ? state.running : Boolean((lastMode || page) && !error));
  const speakers = useSongloftSpeakers();
  const onLogout = (accountId: string) => {
    removeAccountFromReads(cache, accountId);
    speakers.removeAccount(accountId);
  };
  const lastMusicRevision = useRef<number | null>(null);
  useEffect(() => { if (musicVisible) lastMusicRevision.current = revision; }, [musicVisible, revision]);
  useEffect(() => {
    if (state && !page) setPage(selected);
  }, [state, page, selected]);
  const navigate = (tab: Page, showAccount = false) => {
    setAccountSetup(showAccount);
    setPage(tab);
    if (tab !== 'settings') {
      setLastMode(tab);
      try { localStorage.setItem('xmhub-songloft-mode', tab); } catch { /* Storage is optional. */ }
    }
  };

  const allPages: readonly Page[] = ['cloud', 'local', 'settings'];
  const musicMounted = musicVisible || Boolean(state?.running && lastMusicRevision.current !== null);
  const renderedPanelIds = new Set<Page>();
  if (musicMounted) renderedPanelIds.add(mode);
  if (!state && !musicVisible) renderedPanelIds.add(selected);
  else if (state && selected === 'settings') renderedPanelIds.add('settings');
  else if (state && !state.running) renderedPanelIds.add(selected);

  return <div className="sl-workbench">
    <div className="sl-toolbar">
      <SegmentedControl role="tablist" idPrefix="sl-page" options={[
        { id: 'cloud', label: '小米云播放' }, { id: 'local', label: 'DLNA播放' }, { id: 'settings', label: '设置' },
      ]} value={selected} onChange={id => navigate(id as Page)} ariaLabel="点歌台页面" />
      <button type="button" className="hg-btn hg-btn-sm" onClick={() => { refresh(); refreshDevices(); }}>刷新</button>
    </div>
    {error && <p role="alert" className="hg-modal-danger-box">{error}</p>}
    {musicMounted && <SegmentedTabPanel
      idPrefix="sl-page"
      optionId={mode}
      className="sl-music-pages"
      hidden={!musicVisible}
    >
      <SongloftLibrary local={mode === 'local'} visible={musicVisible} revision={musicVisible ? revision : lastMusicRevision.current!}
        deviceRevision={deviceRevision} speakers={speakers} refresh={refresh} openSettings={() => navigate('settings', true)}
        switchMode={targetMode => navigate(targetMode)} />
    </SegmentedTabPanel>}
    {!state ? !musicVisible && (error
      ? <SegmentedTabPanel idPrefix="sl-page" optionId={selected} />
      : <section className="sl-card sl-loading" aria-busy="true" role="tabpanel"
          id={segmentedPanelId('sl-page', selected)} aria-labelledby={segmentedTabId('sl-page', selected)}>
          <p role="status">正在读取点歌台状态…</p>
        </section>)
      : selected === 'settings' ? <SegmentedTabPanel idPrefix="sl-page" optionId="settings" className="sl-settings-panel">
          <SongloftSettings state={state} mode={mode} accountSetup={accountSetup} revision={revision}
            refresh={refresh} refreshDevices={refreshDevices} onLogout={onLogout} openMusic={() => navigate(mode)} />
        </SegmentedTabPanel>
      : !state.running && <section className="sl-card" role="tabpanel"
          id={segmentedPanelId('sl-page', selected)} aria-labelledby={segmentedTabId('sl-page', selected)}>
          <h2>音乐引擎已停止</h2>
          <p>在设置中启动音乐引擎，即可打开曲库和歌单。</p>
          <button type="button" className="hg-btn hg-btn-primary" onClick={() => navigate('settings')}>去设置</button>
        </section>}
    {allPages.filter(id => !renderedPanelIds.has(id)).map(id => (
      <SegmentedTabPanel key={id} idPrefix="sl-page" optionId={id} hidden />
    ))}
  </div>;
}
