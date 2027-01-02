import React, { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { NvrRecordingModePicker } from '../../frontend/src/workbenches/nvr/NvrRecordingMode';
import { NvrFullscreenStage, useNvrFullscreen } from '../../frontend/src/workbenches/nvr/NvrFullscreenStage';
import { WheelColumn, WheelGroup } from '../../frontend/src/components/WheelPicker';
import { FolderBrowserModal } from '../../frontend/src/components/FolderBrowserModal';
import { UpdateCenterDialog } from '../../frontend/src/components/UpdateCenterDialog';
import { ModalStackHost } from '../../frontend/src/components/ModalStack';
import { AdaptivePicker } from '../../frontend/src/components/AdaptivePicker';
import { HyperGlassModal } from '../../frontend/src/components/HyperGlassModal';
import { MiCloudBackupWorkbench } from '../../frontend/src/workbenches/MiCloudBackupWorkbench';
import { BatchManageTasksModal } from '../../frontend/src/workbenches/micloudbackup/BatchManageTasksModal';
import { AccountLoginModal, E2eeUnlockModal } from '../../frontend/src/workbenches/micloudbackup/AccountModals';
import { SongloftWorkbench } from '../../frontend/src/workbenches/SongloftWorkbench';
import { ReorderList } from '../../frontend/src/workbenches/songloft/ReorderList';
import { setInlineWorkbenchRuntimeContext } from '../../frontend/src/lib/workbenchClient';
import { DiagnosticsModal } from '../../frontend/src/components/DiagnosticsModal';
import { newDiagnosticsQuery } from '../../frontend/src/lib/diagnosticsClient';
import { WorkbenchShell } from '../../frontend/src/workbenches/WorkbenchShell';
// The production stylesheet includes the shared controls and the cloud backup filter overrides.
import css from './adapters/micloudbackup/ui/styles.css';
import nvrTimelineCss from '../../frontend/src/workbenches/nvr/nvrTimeline.css';
const root = location.pathname.endsWith('shadow.html') ? document.body.attachShadow({mode:'open'}) : document.body;
const externalHostBtn = document.createElement('button');
externalHostBtn.id = 'sl-reorder-host-btn';
externalHostBtn.type = 'button';
externalHostBtn.textContent = 'External Host Button';
document.documentElement.appendChild(externalHostBtn);
root.appendChild(document.createElement('style')).textContent = __FIXTURE_CSS__;
// Record popup and anchor navigation locally, including clicks inside the ShadowRoot.
window.authNavigation = [];
window.open = url => {
  window.authNavigation.push(['popup', url]);
  return {location:{replace:target=>window.authNavigation.push(['navigate', target])}, close(){}};
};
window.addEventListener('click', event => {
  const link = event.composedPath().find(node=>node instanceof HTMLAnchorElement);
  if (link && /^https?:/.test(link.protocol)) {
    event.preventDefault();
    window.authNavigation.push(['tab', link.href]);
  }
}, true);
function Wheel({allDisabled}) {
  const [value, set] = useState('A'), [changes, record] = useState('');
  return <section><WheelGroup><WheelColumn ariaLabel={allDisabled ? 'disabled' : 'wheel'}
    options={['A','B','C'].map(value => ({value,label:value,disabled:allDisabled || value==='B'}))}
    value={value} onChange={v=>{set(v);record(log=>log+v)}}/></WheelGroup><output>{changes}</output></section>;
}
function UpdateFixture({onClose}) {
  const [hasUpdate, setUpdate] = useState(true);
  const [checkingAll, setChecking] = useState(false);
  return <UpdateCenterDialog snapshot={{hub:{targetKey:'hub', id:'hub', name:'Hub', currentVersion:'1',
    latestVersion:'2', hasUpdate, eligible:true, canCheck:true}, plugins:[]}}
    checkingAll={checkingAll} onClose={onClose} onCheckAll={()=>{setChecking(true);
      window.finishCheck=()=>{setUpdate(false);setChecking(false)};}}/>;
}
function DesktopCases() {
  const [value, setValue] = useState('0');
  const [query, setQuery] = useState(newDiagnosticsQuery), [busy, setBusy] = useState(false);
  return <><AdaptivePicker id="long" sheetTitle="Long" variant="dual-line" value={value} onChange={setValue}
    options={Array.from({length:40},(_,i)=>({value:String(i),label:'Row '+i}))}/>
    <DiagnosticsModal query={query} loading={busy} packages={[]} snapshot={null} error={null}
      onQueryChange={next=>{setQuery(next);setBusy(true)}}/>
    <button id="finish" onClick={()=>setBusy(false)}>Finish request</button></>;
}
function ModalFocusFixture() {
  const [kind, setKind] = useState('');
  const [disA, setDisA] = useState(false);
  const [showB, setShowB] = useState(true);
  const [allDis, setAllDis] = useState(false);
  const [nested, setNested] = useState(false);
  const tasks = [
    { id: 't1', name: '相册备份', taskType: 'gallery', targetDir: '/data/photos', runtimeState: 'idle', lastRunStatus: 'success', syncedCount: 10, failedCount: 0 },
    { id: 't2', name: '云盘备份', taskType: 'drive', targetDir: '/data/drive', runtimeState: 'idle', lastRunStatus: 'success', syncedCount: 5, failedCount: 0 },
  ];
  const account = { accountId: 'acc1', nickname: '测试账号', status: 'active' };
  return <>
    <button id="open-recovery-modal" onClick={()=>{setDisA(false);setShowB(true);setAllDis(false);setNested(false);setKind('recovery')}}>Recovery</button>
    <button id="open-batch-modal" onClick={()=>{setInlineWorkbenchRuntimeContext('micloudbackup',{basePath:'/fixture',marketPath:'/'});setKind('batch')}}>Batch</button>
    <button id="open-login-modal" onClick={()=>{setInlineWorkbenchRuntimeContext('micloudbackup',{basePath:'/fixture',marketPath:'/'});setKind('login')}}>Login</button>
    <button id="open-e2ee-modal" onClick={()=>{setInlineWorkbenchRuntimeContext('micloudbackup',{basePath:'/fixture',marketPath:'/'});setKind('e2ee')}}>E2EE</button>
    <HyperGlassModal isOpen={kind==='recovery'} modalId="recovery-modal" title="Recovery" dialogTestId="recovery-dialog"
      closeDisabled={allDis} coveredByNestedModal={nested} triggerElementId="open-recovery-modal" onClose={()=>setKind('')}>
      <button data-testid="rec-a" disabled={allDis || disA} onClick={()=>setDisA(true)}>Disable Self</button>
      {showB ? <button data-testid="rec-b" disabled={allDis} onClick={()=>setShowB(false)}>Unmount Self</button> : null}
      <button data-testid="rec-c" disabled={allDis} onClick={()=>setAllDis(true)}>Disable All</button>
      <button data-testid="rec-open-nested" disabled={allDis} onClick={()=>setNested(true)}>Nested</button>
    </HyperGlassModal>
    <button id="rec-reenable" onClick={()=>setAllDis(false)}>Reenable</button>
    <HyperGlassModal isOpen={nested} modalId="recovery-nested" title="Nested" nested dialogTestId="recovery-nested-dialog"
      onClose={()=>setNested(false)}>
      <button data-testid="rec-nested-btn" onClick={()=>setNested(false)}>Nested Action</button>
    </HyperGlassModal>
    <BatchManageTasksModal isOpen={kind==='batch'} tasks={tasks} accounts={[account]}
      onClose={()=>setKind('')} onTasksChanged={async ()=>tasks} onNotify={()=>{}}/>
    <AccountLoginModal isOpen={kind==='login'} reloginAccount={null} onClose={()=>setKind('')} onSuccess={()=>setKind('')}/>
    <E2eeUnlockModal account={kind==='e2ee' ? account : null} onClose={()=>setKind('')} onUnlocked={()=>setKind('')}/>
  </>;
}
function NvrStageFixture() {
  const controls = useNvrFullscreen();
  return <NvrFullscreenStage controls={controls} paused={false} data-testid="nvr-fs-stage">
    <button id="nvr-fs-trigger" data-nvr-fs-trigger="true" onClick={()=>controls.toggleFullscreen()}>Fullscreen</button>
    <button id="nvr-fs-neg" tabIndex={-1}>Skip</button>
    <details><summary id="nvr-fs-summary">Details</summary><button id="nvr-fs-hidden">Collapsed</button></details>
    <div inert={true}><button id="nvr-fs-inert">Inert</button></div>
    <button id="nvr-fs-last">Last</button>
    <div aria-hidden="true"><button id="nvr-fs-aria-hidden">Hidden</button></div>
  </NvrFullscreenStage>;
}
function NvrFullscreenBarFixture() {
  const controls = useNvrFullscreen();
  const [playing, setPlaying] = useState(true);
  const [muted, setMuted] = useState(false);
  return <NvrFullscreenStage controls={controls} paused={!playing} data-testid="nvr-fs-bar-stage"
    bar={{
      playing,
      canPlay: true,
      onTogglePlay: () => setPlaying(v => !v),
      mute: { muted, onToggleMute: () => setMuted(v => !v) },
      fullscreen: {
        active: controls.fullscreen,
        onToggle: () => void controls.toggleFullscreen(),
        testId: 'nvr-fs-bar-trigger',
      },
      scrubber: { currentTime: 12, duration: 120, onSeek: () => {} },
    }}>
    <div style={{ width: '100%', height: 240, background: '#1e293b' }} />
  </NvrFullscreenStage>;
}
function ReorderFocusFixture() {
  const [items, setItems] = useState([
    { id: 1, title: '第一首' },
    { id: 2, title: '第二首' },
    { id: 3, title: '第三首' },
  ]);
  const [saving, setSaving] = useState(false);
  return <section data-testid="sl-reorder-fixture">
    <ReorderList
      items={items}
      editing
      disabled={saving}
      onMove={(move) => {
        setSaving(true);
        window.finishReorder = () => {
          setItems((prev) => {
            const moved = prev.find(i => i.id === move.songId);
            const rest = prev.filter(i => i.id !== move.songId);
            const anchor = rest.findIndex(i => i.id === (move.beforeId ?? move.afterId));
            if (!moved || anchor === -1) return prev;
            rest.splice(anchor + (move.afterId !== undefined ? 1 : 0), 0, moved);
            return rest;
          });
          setSaving(false);
        };
      }}
      render={(item) => <span>{item.title}</span>}
    />
  </section>;
}
function App() {
  const [modal, setModal] = useState('');
  const [diagQuery, setDiagQuery] = useState(()=>({...newDiagnosticsQuery(), scope:'all'}));
  if (modal === 'workbench-shell') {
    return (
      <WorkbenchShell
        meta={{ pluginId: 'qbittorrent', label: 'qBittorrent 下载器', icon: 'download', port: 9304 }}
        themeTarget={root instanceof ShadowRoot ? root : null}
      >
        <section className="hg-card">
          <h2>下载任务列表</h2>
          {Array.from({ length: 30 }, (_, i) => (
            <div key={i} data-testid={`synthetic-task-${i}`} style={{ minHeight: 72, padding: '12px 0' }}>
              Synthetic Task #{i + 1}
            </div>
          ))}
        </section>
      </WorkbenchShell>
    );
  }
  return <>
    <ModalFocusFixture/>
    <button id="open-workbench-shell" onClick={()=>setModal('workbench-shell')}>WorkbenchShell</button>
    <button id="open-folder" onClick={()=>setModal('folder')}>Folder</button>
    <button id="open-stack" onClick={()=>setModal('stack')}>Stack</button>
    <button id="open-diag" onClick={()=>setModal('diag')}>Diagnostics</button>
    <button id="updateCenterBtn" onClick={()=>setModal('updates')}>Updates</button>
    {modal==='updates' && <UpdateFixture onClose={()=>setModal('')}/>}
    <button id="open-backup" onClick={()=>{setInlineWorkbenchRuntimeContext('micloudbackup',
      {basePath:'/fixture',marketPath:'/'});setModal('backup')}}>Backup</button>
    {modal==='backup' && <MiCloudBackupWorkbench/>}
    <button id="open-songloft" onClick={()=>{setInlineWorkbenchRuntimeContext('songloft',
      {basePath:'/fixture',marketPath:'/'});setModal('songloft')}}>Songloft</button>
    {modal==='songloft' && <SongloftWorkbench/>}
    <button id="open-reorder-focus" onClick={()=>setModal('reorder-focus')}>ReorderFocus</button>
    {modal==='reorder-focus' && <ReorderFocusFixture/>}
    <NvrRecordingModePicker ctx={{basePath:'/fixture'}} camera={{id:'demo',recordingMode:'motion',motionSensitivity:'medium'}}
      disabled={false} onUpdated={()=>{}}/>
    <NvrStageFixture/>
    <NvrFullscreenBarFixture/>
    <Wheel allDisabled={false}/><Wheel allDisabled={true}/>
    <DesktopCases/>
    {modal==='folder' && <FolderBrowserModal modalId="folder" title="Folder" storageLabel="Test"
      directories={['/demo/Photos','/demo/Photos/Child']} initialPath="/demo" rootPath="/demo"
      triggerElementId="open-folder" onCancel={()=>setModal('')} onConfirm={()=>setModal('')}/>}
    <ModalStackHost stack={modal==='stack' ? [{id:'stack',title:'Stack',triggerElementId:'open-stack'}]
      : modal==='diag' ? [{id:'diag',title:'Diagnostics',triggerElementId:'open-diag'}] : []}
      lastRestoredTriggerId={null} onPopTop={()=>setModal('')}
      renderBody={({entry})=> entry.id==='diag'
        ? <DiagnosticsModal query={diagQuery} loading={false} packages={[]} snapshot={null} error={null}
            onQueryChange={setDiagQuery}/>
        : <><button id="before-anchor">Before</button><div tabIndex={-1} id="anchor">
            <button id="after-anchor">After</button></div>
            <details><summary id="paths">Paths</summary><button id="per-path">Override</button></details></>}
      renderFooter={()=> <button id="footer">Done</button>}/>
  </>;
}
createRoot(root.appendChild(document.createElement('main'))).render(<App/>);
