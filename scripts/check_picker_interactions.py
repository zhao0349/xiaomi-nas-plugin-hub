#!/usr/bin/env python3
"""Synthetic component keyboard and scroll regression checks for the frontend gate."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.chromium_cdp import CDPClient, find_chromium_binary

_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open

WAIT_FOR_JS = """window.__waitFor = (predicate, timeoutMs) => new Promise((resolve, reject) => {
  const deadline = Date.now() + timeoutMs;
  const evalCond = () => {
    const r = document.body?.shadowRoot || document;
    const q = s => r.querySelector(s);
    return Boolean(predicate(r, q));
  };
  try {
    if (evalCond()) { resolve(true); return; }
  } catch (err) {
    reject(err);
    return;
  }
  let done = false;
  let rafId = 0;
  let scheduledTimer = 0;
  let observedShadow = null;
  const docObserver = new MutationObserver(() => scheduleCheck());
  const shadowObserver = new MutationObserver(() => scheduleCheck());
  const cleanup = () => {
    if (done) return;
    done = true;
    docObserver.disconnect();
    shadowObserver.disconnect();
    document.removeEventListener('focusin', scheduleCheck, true);
    if (rafId) cancelAnimationFrame(rafId);
    if (scheduledTimer) clearTimeout(scheduledTimer);
    clearTimeout(timerId);
  };
  const attachShadowObserver = () => {
    const sr = document.body?.shadowRoot;
    if (sr && sr !== observedShadow) {
      shadowObserver.disconnect();
      observedShadow = sr;
      shadowObserver.observe(sr, {subtree: true, childList: true, attributes: true, characterData: true});
    }
  };
  const check = () => {
    if (done) return;
    attachShadowObserver();
    try {
      if (evalCond()) { cleanup(); resolve(true); return; }
    } catch (err) {
      cleanup();
      reject(err);
      return;
    }
    if (Date.now() >= deadline) {
      cleanup();
      resolve(false);
    }
  };
  const scheduleCheck = () => {
    if (done || scheduledTimer) return;
    scheduledTimer = setTimeout(() => {
      scheduledTimer = 0;
      check();
    }, 0);
  };
  const rootNode = document.documentElement || document;
  if (rootNode) {
    docObserver.observe(rootNode, {subtree: true, childList: true, attributes: true, characterData: true});
  }
  attachShadowObserver();
  document.addEventListener('focusin', scheduleCheck, true);
  const tick = () => {
    if (done) return;
    check();
    if (!done) rafId = requestAnimationFrame(tick);
  };
  rafId = requestAnimationFrame(tick);
  const timerId = setTimeout(() => {
    if (done) return;
    check();
    if (!done) { cleanup(); resolve(false); }
  }, timeoutMs);
});"""

FIXTURE = """
import React, { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { NvrRecordingModePicker } from './frontend/src/workbenches/nvr/NvrRecordingMode';
import { NvrFullscreenStage, useNvrFullscreen } from './frontend/src/workbenches/nvr/NvrFullscreenStage';
import { WheelColumn, WheelGroup } from './frontend/src/components/WheelPicker';
import { FolderBrowserModal } from './frontend/src/components/FolderBrowserModal';
import { UpdateCenterDialog } from './frontend/src/components/UpdateCenterDialog';
import { ModalStackHost } from './frontend/src/components/ModalStack';
import { AdaptivePicker } from './frontend/src/components/AdaptivePicker';
import { HyperGlassModal } from './frontend/src/components/HyperGlassModal';
import { MiCloudBackupWorkbench } from './frontend/src/workbenches/MiCloudBackupWorkbench';
import { BatchManageTasksModal } from './frontend/src/workbenches/micloudbackup/BatchManageTasksModal';
import { AccountLoginModal, E2eeUnlockModal } from './frontend/src/workbenches/micloudbackup/AccountModals';
import { SongloftWorkbench } from './frontend/src/workbenches/SongloftWorkbench';
import { ReorderList } from './frontend/src/workbenches/songloft/ReorderList';
import { setInlineWorkbenchRuntimeContext } from './frontend/src/lib/workbenchClient';
import { DiagnosticsModal } from './frontend/src/components/DiagnosticsModal';
import { newDiagnosticsQuery } from './frontend/src/lib/diagnosticsClient';
import { WorkbenchShell } from './frontend/src/workbenches/WorkbenchShell';
// The production stylesheet includes the shared controls and the cloud backup filter overrides.
import css from './adapters/micloudbackup/ui/styles.css';
import nvrTimelineCss from './frontend/src/workbenches/nvr/nvrTimeline.css';
const root = location.pathname.endsWith('shadow.html') ? document.body.attachShadow({mode:'open'}) : document.body;
const externalHostBtn = document.createElement('button');
externalHostBtn.id = 'sl-reorder-host-btn';
externalHostBtn.type = 'button';
externalHostBtn.textContent = 'External Host Button';
document.documentElement.appendChild(externalHostBtn);
root.appendChild(document.createElement('style')).textContent = css + '\\n' + nvrTimelineCss;
__WAIT_FOR_JS__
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
""".replace('__WAIT_FOR_JS__', WAIT_FOR_JS)


def _launch_chromium(chrome_bin: str, profile_root: Path, stack: ExitStack) -> CDPClient:
    """Launch an isolated headless Chromium instance and return an enabled CDPClient."""
    ws_url = ''
    for idx in range(2):
        prof = profile_root / f'chrome-prof-{idx}'
        prof.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(
            [
                chrome_bin,
                '--headless=new',
                '--remote-debugging-port=0',
                '--remote-allow-origins=*',
                f'--user-data-dir={prof}',
                '--no-first-run',
                '--no-default-browser-check',
                '--disable-background-networking',
                '--disable-dev-shm-usage',
                '--password-store=basic',
                '--use-mock-keychain',
                '--disable-sync',
                '--disable-extensions',
                '--disable-gpu',
                '--no-sandbox',
                '--hide-scrollbars',
                'about:blank',
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        stack.callback(_terminate_process, proc)
        port_f, dl, cdp_p = prof / 'DevToolsActivePort', time.time() + 45.0, None
        while time.time() < dl and proc.poll() is None:
            if cdp_p is None and port_f.is_file():
                lines = port_f.read_text(encoding='utf-8').splitlines()
                cdp_p = int(lines[0].strip()) if lines and lines[0].strip().isdigit() else None
            if cdp_p is not None:
                try:
                    with _NO_PROXY_OPEN(f'http://127.0.0.1:{cdp_p}/json/list', timeout=2.0) as r:
                        pts = [
                            t
                            for t in json.loads(r.read().decode('utf-8'))
                            if t.get('type') == 'page' and t.get('webSocketDebuggerUrl')
                        ]
                        if pts:
                            ws_url = str(pts[0]['webSocketDebuggerUrl'])
                            break
                except Exception:
                    pass
            time.sleep(0.05)
        if ws_url:
            break
        _terminate_process(proc)
    if not ws_url:
        raise RuntimeError('Timed out waiting for headless Chromium CDP target')

    cdp = CDPClient(ws_url)
    stack.callback(cdp.close)
    cdp.call('Page.enable')
    cdp.call('Runtime.enable')
    cdp.call('DOM.enable')
    return cdp


def _run_picker_pass(cdp: CDPClient, filename: str, fixture_url: str) -> None:
    """Run all mobile and desktop interaction checks for a single fixture document."""
    cdp.call('Emulation.setDeviceMetricsOverride', {
        'width': 390, 'height': 844, 'deviceScaleFactor': 1, 'mobile': True,
    })
    cdp.call('Emulation.setTouchEmulationEnabled', {'enabled': True, 'maxTouchPoints': 5})

    # Keep all selector access root-scoped; focus inside a ShadowRoot is not document.activeElement.
    def js(expr):
        return cdp.eval_js(f"(() => {{const r=document.body?.shadowRoot || document;"
                           f"const q=s=>r.querySelector(s);return ({expr});}})()")

    def wait(expr, timeout_s=5.0):
        deadline = time.monotonic() + timeout_s
        while True:
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            script = (
                f"(typeof window.__waitFor === 'function' "
                f"? window.__waitFor((r, q) => ({expr}), {remaining_ms}) "
                f": '__not_ready__')"
            )
            try:
                res = cdp.eval_js(script)
                if res is True:
                    return
                if res == '__not_ready__' and time.monotonic() < deadline:
                    time.sleep(0.015)
                    continue
                raise AssertionError(f'Picker interaction failed ({filename}): {expr}')
            except RuntimeError as exc:
                msg = str(exc)
                if ('Execution context was destroyed' in msg or 'Cannot find context' in msg) and time.monotonic() < deadline:
                    time.sleep(0.01)
                    continue
                raise

    def select(selector):
        return f'q({json.dumps(selector)})'

    def focus(selector):
        js(f'{select(selector)}.focus()')
        wait(f'!!{select(selector)} && r.activeElement === {select(selector)}')

    def check_focus(selector):
        wait(f'!!{select(selector)} && r.activeElement === {select(selector)}')

    def ax_name(selector):
        res = cdp.call('Runtime.evaluate', {
            'expression': f"(document.body?.shadowRoot || document).querySelector({json.dumps(selector)})",
            'returnByValue': False,
        })
        object_id = (res.get('result') or {}).get('objectId')
        assert object_id, f'Element not found for AX name check: {selector}'
        try:
            tree = cdp.call('Accessibility.getPartialAXTree', {
                'objectId': object_id,
                'fetchRelatives': False,
            })
            nodes = tree.get('nodes') or []
            for node in nodes:
                if not node.get('ignored'):
                    return str((node.get('name') or {}).get('value') or '')
            raise AssertionError(f'No non-ignored AX node for {selector}: {nodes}')
        finally:
            cdp.call('Runtime.releaseObject', {'objectId': object_id})

    def click_tab(group, label):
        tabs = select(f'[role=tablist][aria-label="{group}"]')
        js(f'[...{tabs}.querySelectorAll("[role=tab]")].find(t=>'
           f't.querySelector(".hg-segmented-label").textContent.trim() === {json.dumps(label)}).click()')

    def press(key, shift=False):
        code = {'Tab': 9, 'ArrowRight': 39, 'ArrowDown': 40, 'Escape': 27, 'Enter': 13, 'End': 35, ' ': 32}[key]
        for kind in ('keyDown', 'keyUp'):
            event = {'type': kind, 'key': key, 'code': 'Space' if key == ' ' else key, 'windowsVirtualKeyCode': code,
                     'modifiers': 8 if shift else 0}
            if key == 'Enter' and kind == 'keyDown':
                event['text'] = '\r'
            cdp.call('Input.dispatchKeyEvent', event)

    for _ in (filename,):
        cdp.call('Page.navigate', {'url': f'{fixture_url}/{filename}'})
        trigger = '[data-testid="nvr-mode-demo-trigger"]'
        wait(f'location.pathname.endsWith({json.dumps(filename)}) && !!{select(trigger)} && '
             f'Boolean(document.body.shadowRoot) === {str(filename == "shadow.html").lower()}')
        js(f'{select(trigger)}.click()')
        cancel = '.hg-picker-sheet-action:not(.is-confirm)'
        check_focus(cancel)
        press('Tab', shift=True)
        check_focus('[role=radio][aria-checked=true]')
        press('ArrowRight')
        check_focus('[role=radio][aria-checked=true][tabindex="0"]')
        wait("r.activeElement.textContent.trim() === '高'")
        press('Tab')
        check_focus(cancel)
        press('Escape')
        wait("!q('.hg-picker-sheet-backdrop')")
        check_focus(trigger)

        # Keyboard activation really replaces the focused folder button and
        # moves focus to the stable group. Forward/backward Tab must resume from there.
        js("q('#open-folder').click()")
        folder = '[data-testid="folder-item-/demo/Photos"]'
        child = '[data-testid="folder-item-/demo/Photos/Child"]'
        wait(f'!!{select(folder)}')
        focus(folder)
        press('Enter')
        wait(f'!!{select(child)}')
        check_focus('.hg-folder-tree-list')
        press('Tab')
        check_focus(child)
        # Both clipboard paths fail. Tab should still advance normally from the copy button.
        js("""(Object.defineProperty(navigator,'clipboard',{configurable:true,value:null}),
               document.execCommand=()=>false, true)""")
        press('Tab', shift=True)
        check_focus('[data-testid=folder-browser-copy-btn]')
        press('Enter')
        wait("q('[data-testid=folder-browser-dialog]')?.textContent.includes('请手动复制路径')")
        check_focus('[data-testid=folder-browser-copy-btn]')
        press('Tab')
        check_focus(child)
        press('Enter')
        wait("!!q('[data-testid=folder-browser-empty-list]')")
        check_focus('.hg-folder-tree-list')
        press('Tab', shift=True)
        check_focus('[data-testid=folder-browser-copy-btn]')
        focus('.hg-folder-tree-list')
        press('Tab')
        check_focus('.hg-folder-new-row input')
        press('Escape')
        wait("!q('.hg-folder-tree-list')")
        check_focus('#open-folder')

        # Deny the asynchronous write only after the user has moved on.
        # A closed dialog must not attempt a late copy, even if it could succeed.
        press('Enter')
        wait(f'!!{select(folder)}')
        js("""(Object.defineProperty(navigator,'clipboard',{configurable:true,value:{
              writeText:()=>new Promise((_,reject)=>{window.denyCopy=()=>reject(new Error('denied'))})
            }}), document.execCommand=()=>{window.fallbackCopies++;return false}, true)""")
        for key, target, attempts in (('Tab', folder, 1), ('Escape', '#open-folder', 0)):
            focus('[data-testid=folder-browser-copy-btn]')
            js('(window.denyCopy=null, window.fallbackCopies=0)')
            press('Enter')
            wait("typeof window.denyCopy === 'function'")
            press(key)
            check_focus(target)
            js('new Promise(done=>{window.denyCopy();requestAnimationFrame(()=>done(true))})')
            if key == 'Tab':
                wait("q('[data-testid=folder-browser-dialog]')?.textContent.includes('请手动复制路径')")
            check_focus(target)
            assert js('window.fallbackCopies') == attempts, f'unexpected number of fallback copies after {key}'

        # Copy-path button must keep a full accessible name with action verb before and
        # after click at both 360px (label visible) and 359px (label hidden via CSS).
        js("""(Object.defineProperty(navigator,'clipboard',{configurable:true,value:{
              writeText:()=>Promise.resolve()
            }}), true)""")
        for width, expect_hidden in ((360, False), (359, True)):
            cdp.call('Emulation.setDeviceMetricsOverride', {
                'width': width, 'height': 844, 'deviceScaleFactor': 1, 'mobile': True,
            })
            js("q('#open-folder').click()")
            copy_btn = '[data-testid=folder-browser-copy-btn]'
            wait(f'!!{select(copy_btn)} && !{select(copy_btn)}.disabled')
            wait(f"(getComputedStyle({select(copy_btn + ' .hg-folder-btn-label')}).display === 'none') === {str(expect_hidden).lower()}")
            before_name = ax_name(copy_btn)
            assert before_name == '复制路径（当前目录）', f'{filename}@{width}px before copy: {before_name!r}'
            if not expect_hidden:
                visible_before = js(f"{select(copy_btn + ' .hg-folder-btn-label')}.textContent.trim()")
                assert before_name.startswith(visible_before), f'{filename}@{width}px label mismatch: {visible_before!r} vs {before_name!r}'
            js(f'{select(copy_btn)}.click()')
            wait(f"{select(copy_btn)}?.getAttribute('data-copied') === 'true'")
            after_name = ax_name(copy_btn)
            assert after_name == '已复制当前目录路径', f'{filename}@{width}px after copy: {after_name!r}'
            if not expect_hidden:
                visible_after = js(f"{select(copy_btn + ' .hg-folder-btn-label')}.textContent.trim()")
                assert after_name.startswith(visible_after), f'{filename}@{width}px copied label mismatch: {visible_after!r} vs {after_name!r}'
            js("q('[data-testid=folder-browser-close]').click()")
            wait("!q('[data-testid=folder-browser-dialog]')")
        cdp.call('Emulation.setDeviceMetricsOverride', {
            'width': 390, 'height': 844, 'deviceScaleFactor': 1, 'mobile': True,
        })

        # Closing and moving to another control can happen before the next frame.
        # A delayed focus retry must not undo the second action.
        js("q('#open-folder').click()")
        wait("!!q('[data-testid=folder-browser-close]')")
        js("(q('[data-testid=folder-browser-close]').click(), q('#open-stack').focus())")
        js('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        check_focus('#open-stack')

        # A whole-list result can remove a row while its menu (not the trigger)
        # owns focus. The re-mounted row in the collapsed section starts closed.
        for move_away in (False, True):
            js("q('#updateCenterBtn').click()")
            close = 'button[aria-label="关闭更新中心"]'
            check_focus(close)
            all_btn, row = '[data-testid=hg-uc-check-all-btn]', '#hg-uc-menu-btn-hub'
            js(f'{select(all_btn)}.click()')
            focus(row)
            press('Enter')
            wait("r.activeElement?.getAttribute('role') === 'menuitem'")
            if move_away:
                focus(close)
            js('window.finishCheck()')
            check_focus(close if move_away else all_btn)
            wait(f'!{select(row)}')
            js("q('[data-testid=hg-uc-uptodate-section] button').click()")
            wait(f"{select(row)}?.getAttribute('aria-expanded') === 'false'")
            press('Escape')
            wait("!q('[aria-label=更新中心]')")

        # The stack host has its own trap, but uses the same relative focus rule.
        js("q('#open-stack').click()")
        check_focus('.hg-modal-close-btn')
        js('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        for shift, neighbor in ((False, '#after-anchor'), (True, '#before-anchor')):
            focus('#anchor')
            press('Tab', shift)
            check_focus(neighbor)
        # A closed path list must expose its disclosure, never its hidden controls.
        focus('#after-anchor')
        press('Tab')
        check_focus('#paths')
        press('Tab')
        check_focus('#footer')
        press('Tab', shift=True)
        check_focus('#paths')
        press('Enter')
        press('Tab')
        check_focus('#per-path')
        press('Tab', shift=True)
        check_focus('#paths')
        press('Enter')
        press('Tab')
        check_focus('#footer')
        press('Tab')
        check_focus('.hg-modal-close-btn')
        press('Tab', shift=True)
        check_focus('#footer')
        focus('#open-folder')  # genuinely outside the active dialog
        press('Tab')
        check_focus('.hg-modal-close-btn')
        press('Escape')
        wait("!q('#anchor')")

        # Interior Tab inside <input type="datetime-local"> in DiagnosticsModal must advance
        # native date/time segments rather than jumping immediately to the next input.
        js("q('#open-diag').click()")
        check_focus('.hg-modal-close-btn')
        js("q('[data-testid=\"hg-diag-filters-disclosure\"] > summary')?.click()")
        wait("Boolean(q('[data-testid=\"hg-diag-filters-disclosure\"]')?.open)")
        dt_from = '.hg-modal-dialog input[type="datetime-local"]'
        wait(f'r.querySelectorAll({json.dumps(dt_from)}).length === 2')
        js(f'r.querySelectorAll({json.dumps(dt_from)})[0].focus()')
        wait(f'r.activeElement === r.querySelectorAll({json.dumps(dt_from)})[0]')
        press('Tab')
        wait(f'r.activeElement === r.querySelectorAll({json.dumps(dt_from)})[0]')
        press('Tab', shift=True)
        wait(f'r.activeElement === r.querySelectorAll({json.dumps(dt_from)})[0]')
        for _ in range(10):
            press('Tab')
            if js(f'r.activeElement === r.querySelectorAll({json.dumps(dt_from)})[1]'):
                break
        wait(f'r.activeElement === r.querySelectorAll({json.dumps(dt_from)})[1]')
        focus('#footer')
        press('Tab')
        check_focus('.hg-modal-close-btn')
        press('Tab', shift=True)
        check_focus('#footer')
        press('Escape')
        wait("!q('.hg-modal-dialog')")
        check_focus('#open-diag')

        # NvrFullscreenStage window fullscreen shares the boundary-only Tab helper:
        # native interior Tab visits <summary> and skips tabIndex=-1 / collapsed <details> / [inert]
        # (aria-hidden alone does not remove an element from native Tab order; real hidden bars use inert),
        # while boundary calculation excludes trailing [aria-hidden="true"] descendants so edges wrap cleanly.
        js("Object.defineProperty(document,'fullscreenEnabled',{configurable:true,get:()=>false})")
        focus('#nvr-fs-trigger')
        press('Enter')
        wait("q('[data-testid=nvr-fs-stage]')?.classList.contains('is-nvr-fullscreen')")
        focus('#nvr-fs-trigger')
        press('Tab')
        check_focus('#nvr-fs-summary')
        press('Tab')
        check_focus('#nvr-fs-last')
        press('Tab')
        check_focus('#nvr-fs-trigger')
        press('Tab', shift=True)
        check_focus('#nvr-fs-last')
        press('Escape')
        wait("!q('[data-testid=nvr-fs-stage]')?.classList.contains('is-nvr-fullscreen')")
        check_focus('#nvr-fs-trigger')

        # Touch/rotated NVR fullscreen bar disables blur layers and keeps the fallback scrim visible.
        js("q('[data-testid=nvr-fs-bar-trigger]').click()")
        wait("q('[data-testid=nvr-fs-bar-stage]')?.classList.contains('is-nvr-fullscreen') && "
             "q('[data-testid=nvr-fs-bar-stage]')?.classList.contains('is-nvr-touch') && "
             "!!q('[data-testid=nvr-fs-bar-stage]')?.getAttribute('data-nvr-rotate')")
        wait("""(()=>{
          const stage = q('[data-testid=nvr-fs-bar-stage]');
          const blur = stage?.querySelector('.nvr-player-bar-blur-layers');
          const scrim = stage?.querySelector('.nvr-player-bar-scrim');
          if (!blur || !scrim) return false;
          const bcs = getComputedStyle(blur), scs = getComputedStyle(scrim);
          return bcs.display === 'none' && scs.backgroundImage.includes('linear-gradient(') && parseFloat(scs.opacity) > 0;
        })()""")
        press('Escape')
        wait("!q('[data-testid=nvr-fs-bar-stage]')?.classList.contains('is-nvr-fullscreen')")

        wheel = '[role=listbox][aria-label=wheel]'
        log = 'r.querySelectorAll("output")[0].textContent'
        height = js(f'{select(wheel)}.querySelector("[role=option]").offsetHeight')

        def settle(column, top):
            # Wait for native scrollend: unlike a synthetic event this also
            # checks Chromium's scroll snap behavior.
            assert js(f"""new Promise(resolve => {{
              const el={select(column)};
              const timeout=setTimeout(()=>resolve(false),3000);
              el.addEventListener('scrollend',()=>{{clearTimeout(timeout);resolve(true)}},{{once:true}});
              el.scrollTop={top};
            }})"""), 'wheel did not settle'

        for offset, active, changes in ((1, 'A', ''), (2, 'C', 'C'), (1, 'C', 'C')):
            settle(wheel, offset * height)
            selected = f'{select(wheel)}.querySelector("[aria-selected=true]")'
            wait(f'{selected}.textContent.trim() === {json.dumps(active)} && '
                 f'{select(wheel)}.scrollTop === {(ord(active)-ord("A")) * height} && '
                 f'{log} === {json.dumps(changes)}')
        # Both key events arrive before Chromium can animate the first scroll.
        focus(wheel)
        js("""(async()=>{ for(const key of ['Home','End']) {
            r.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
            await Promise.resolve();
        } })()""")
        # Native smooth scrolling (if started) may begin on the next frame.
        js("new Promise(resolve=>setTimeout(resolve,500))")
        wait(f'{selected}.textContent.trim() === "C" && {select(wheel)}.scrollTop === {2 * height} && '
             f'{log}.endsWith("AC")')
        disabled = '[role=listbox][aria-label=disabled]'
        settle(disabled, height)
        focus(disabled)
        press('End')
        wait('r.querySelectorAll("output")[1].textContent === ""')
    cdp.call('Emulation.setTouchEmulationEnabled', {'enabled': False})
    cdp.call('Emulation.setDeviceMetricsOverride', {
        'width': 1000, 'height': 840, 'deviceScaleFactor': 1, 'mobile': False,
    })
    for _ in (filename,):
        cdp.call('Page.navigate', {'url': f'{fixture_url}/{filename}'})
        wait(f'location.pathname.endsWith({json.dumps(filename)}) && !!q("#long")')
        focus('#long')
        press('Enter')
        option = '[role=listbox][aria-label=Long] [data-picker-index="1"]'
        wait(f'!!{select(option)}')
        point = js(f'((b)=>({{x:b.x+b.width/2,y:b.y+b.height/2}}))({select(option)}.getBoundingClientRect())')
        cdp.call('Input.dispatchMouseEvent', {'type': 'mouseMoved', **point})
        wait(f'{select(option)}.classList.contains("is-highlighted")')
        press('End')
        js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
        press('Enter')
        wait('q("#long").textContent.includes("Row 39")')

        scope = 'button[aria-label="导出范围"]'
        focus(scope)
        press('Enter')
        wait("r.activeElement?.getAttribute('role') === 'listbox'")
        press('ArrowDown')
        press('Enter')
        check_focus(scope)
        wait(f'{select(scope)}.getAttribute("aria-disabled") === "true" && '
             f'r.getElementById({select(scope)}.getAttribute("aria-describedby")).textContent.includes("全部（含日志）")')
        press('Enter')
        wait(f'{select(scope)}.getAttribute("aria-expanded") === "false"')
        js('q("#finish").click()')
        check_focus(scope)
        press('Enter')
        wait("r.activeElement?.getAttribute('role') === 'listbox'")
        press('Escape')

        # NVR fullscreen playback bar visual & interaction states (desktop blur, fallback scrim, hidden bar).
        js("Object.defineProperty(document,'fullscreenEnabled',{configurable:true,get:()=>false})")
        js("q('[data-testid=nvr-fs-bar-trigger]').click()")
        wait("q('[data-testid=nvr-fs-bar-stage]')?.classList.contains('is-nvr-fullscreen') && "
             "!!q('[data-testid=nvr-fs-bar-stage] .nvr-player-bar.is-fullscreen.is-shown')")
        # 1) Desktop normal: progressive blur layers active and scrim rendered; ancestor bar has no backdrop-filter.
        normal_scrim_bg = js("""(()=>{
          const stage = q('[data-testid=nvr-fs-bar-stage]');
          const bar = stage.querySelector('.nvr-player-bar.is-fullscreen.is-shown');
          const blurWrap = stage.querySelector('.nvr-player-bar-blur-layers');
          const layers = stage.querySelectorAll('.nvr-player-bar-blur-layer');
          const scrim = stage.querySelector('.nvr-player-bar-scrim');
          if (!bar || !blurWrap || layers.length === 0 || !scrim) return '';
          const barCs = getComputedStyle(bar);
          const wrapCs = getComputedStyle(blurWrap);
          const lastLayerCs = getComputedStyle(layers[layers.length - 1]);
          const scrimCs = getComputedStyle(scrim);
          if (bar.hasAttribute('inert') || barCs.visibility !== 'visible' || barCs.pointerEvents !== 'auto') return '';
          if (barCs.backdropFilter !== 'none') return '';
          if (wrapCs.display !== 'block') return '';
          if (!lastLayerCs.backdropFilter.includes('blur(') || lastLayerCs.backdropFilter === 'blur(0px)') return '';
          if (!scrimCs.backgroundImage.includes('linear-gradient(') || parseFloat(scrimCs.opacity) <= 0) return '';
          return scrimCs.backgroundImage;
        })()""")
        assert normal_scrim_bg, f'{filename}: desktop NVR fullscreen bar blur/scrim check failed'
        # 2a) Glass fallback capability: blur layers hidden and scrim switches to fallback gradient.
        js("document.documentElement.setAttribute('data-glass-capability', 'fallback')")
        wait(f"""(()=>{{
          const stage = q('[data-testid=nvr-fs-bar-stage]');
          const blurWrap = stage.querySelector('.nvr-player-bar-blur-layers');
          const scrim = stage.querySelector('.nvr-player-bar-scrim');
          const wrapCs = getComputedStyle(blurWrap), scrimCs = getComputedStyle(scrim);
          return wrapCs.display === 'none' && scrimCs.backgroundImage.includes('linear-gradient(') &&
            parseFloat(scrimCs.opacity) > 0 && scrimCs.backgroundImage !== {json.dumps(normal_scrim_bg)};
        }})()""")
        js("document.documentElement.removeAttribute('data-glass-capability')")
        wait("getComputedStyle(q('[data-testid=nvr-fs-bar-stage] .nvr-player-bar-blur-layers')).display === 'block'")
        # 2b) prefers-reduced-transparency: reduce hides blur layers and uses fallback scrim.
        cdp.call('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-reduced-transparency', 'value': 'reduce'}]})
        wait(f"""(()=>{{
          const stage = q('[data-testid=nvr-fs-bar-stage]');
          const blurWrap = stage.querySelector('.nvr-player-bar-blur-layers');
          const scrim = stage.querySelector('.nvr-player-bar-scrim');
          const wrapCs = getComputedStyle(blurWrap), scrimCs = getComputedStyle(scrim);
          return wrapCs.display === 'none' && scrimCs.backgroundImage.includes('linear-gradient(') &&
            parseFloat(scrimCs.opacity) > 0 && scrimCs.backgroundImage !== {json.dumps(normal_scrim_bg)};
        }})()""")
        cdp.call('Emulation.setEmulatedMedia', {'features': []})
        wait("getComputedStyle(q('[data-testid=nvr-fs-bar-stage] .nvr-player-bar-blur-layers')).display === 'block'")
        # 2c) prefers-reduced-motion: reduce disables fullscreen bar transitions and default restores them.
        assert js("""(()=>{
          const stage = q('[data-testid=nvr-fs-bar-stage]');
          const bar = stage.querySelector('.nvr-player-bar.is-fullscreen.is-shown');
          const leaves = [
            bar?.querySelector(':scope > .nvr-player-track'),
            bar?.querySelector(':scope > .nvr-player-actions'),
            bar?.querySelector('.nvr-player-bar-scrim'),
            bar?.querySelector('.nvr-player-bar-blur-layer'),
          ];
          if (!bar || leaves.some(el => !el)) return false;
          if (getComputedStyle(bar).transitionProperty === 'none') return false;
          return leaves.every(el => {
            const cs = getComputedStyle(el);
            return cs.transitionProperty !== 'none' && parseFloat(cs.transitionDuration) >= 0.1;
          });
        })()"""), f'{filename}: desktop NVR fullscreen bar missing default transitions'
        cdp.call('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-reduced-motion', 'value': 'reduce'}]})
        wait("""(()=>{
          const stage = q('[data-testid=nvr-fs-bar-stage]');
          const bar = stage.querySelector('.nvr-player-bar.is-fullscreen.is-shown');
          const targets = [
            bar,
            bar?.querySelector(':scope > .nvr-player-track'),
            bar?.querySelector(':scope > .nvr-player-actions'),
            bar?.querySelector('.nvr-player-bar-scrim'),
            bar?.querySelector('.nvr-player-bar-blur-layer'),
          ];
          if (targets.some(el => !el)) return false;
          return targets.every(el => {
            const cs = getComputedStyle(el);
            return cs.transitionProperty === 'none' && parseFloat(cs.transitionDuration) <= 0.001;
          });
        })()""")
        cdp.call('Emulation.setEmulatedMedia', {'features': []})
        wait("""(()=>{
          const stage = q('[data-testid=nvr-fs-bar-stage]');
          const bar = stage.querySelector('.nvr-player-bar.is-fullscreen.is-shown');
          const leaves = [
            bar?.querySelector(':scope > .nvr-player-track'),
            bar?.querySelector(':scope > .nvr-player-actions'),
            bar?.querySelector('.nvr-player-bar-scrim'),
            bar?.querySelector('.nvr-player-bar-blur-layer'),
          ];
          if (!bar || leaves.some(el => !el)) return false;
          if (getComputedStyle(bar).transitionProperty === 'none') return false;
          return leaves.every(el => {
            const cs = getComputedStyle(el);
            return cs.transitionProperty !== 'none' && parseFloat(cs.transitionDuration) >= 0.1;
          });
        })()""")
        # 3) Hidden control bar: non-focusable & non-clickable; pointer activity reveals and restores interaction.
        # Move pointer away from the bottom bar so auto-hide (3s) can engage.
        cdp.call('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': 20, 'y': 20})
        wait("""(()=>{
          const bar = q('[data-testid=nvr-fs-bar-stage] .nvr-player-bar.is-fullscreen.is-hidden');
          return !!bar && getComputedStyle(bar).visibility === 'hidden';
        })()""")
        assert js("""(()=>{
          const stage = q('[data-testid=nvr-fs-bar-stage]');
          const bar = stage.querySelector('.nvr-player-bar.is-fullscreen.is-hidden');
          const btn = stage.querySelector('[data-testid=nvr-fs-bar-trigger]');
          if (!bar || !btn) return false;
          const barCs = getComputedStyle(bar);
          if (!bar.hasAttribute('inert') || bar.getAttribute('aria-hidden') !== 'true') return false;
          if (barCs.visibility !== 'hidden' || barCs.pointerEvents !== 'none') return false;
          btn.focus();
          if (r.activeElement === btn) return false;
          const rect = btn.getBoundingClientRect();
          const hit = r.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
          return !hit || !bar.contains(hit);
        })()"""), f'{filename}: hidden NVR fullscreen bar remained focusable or clickable'
        # Reveal bar via pointer movement and confirm focusability & hit-testing recover.
        cdp.call('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': 40, 'y': 40})
        wait("!!q('[data-testid=nvr-fs-bar-stage] .nvr-player-bar.is-fullscreen.is-shown')")
        assert js("""(()=>{
          const stage = q('[data-testid=nvr-fs-bar-stage]');
          const bar = stage.querySelector('.nvr-player-bar.is-fullscreen.is-shown');
          const btn = stage.querySelector('[data-testid=nvr-fs-bar-trigger]');
          if (!bar || !btn) return false;
          const barCs = getComputedStyle(bar);
          if (bar.hasAttribute('inert') || barCs.visibility !== 'visible' || barCs.pointerEvents !== 'auto') return false;
          btn.focus();
          if (r.activeElement !== btn) return false;
          const rect = btn.getBoundingClientRect();
          const hit = r.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
          return !!hit && (hit === btn || btn.contains(hit));
        })()"""), f'{filename}: revealed NVR fullscreen bar did not restore focus or hit-testing'
        press('Escape')
        wait("!q('[data-testid=nvr-fs-bar-stage]')?.classList.contains('is-nvr-fullscreen')")

        # Delayed service responses exercise the actual controls while they are busy.
        js("""(window.rebuildStarts=0, window.fetch=async (path,init)=>{
          const respond=data=>Response.json({ok:true,...data});
          const fail=(error,errorCode,status=503)=>Response.json({ok:false,error,errorCode},{status});
          if (path.includes('recording-mode') || path.endsWith('runs/settings'))
            return new Promise(done=>{window.answer=data=>done(respond(data));});
          if(path.endsWith('/local/state')) return respond({running:true,libraryPath:''});
          if(path.endsWith('/library/sources')) return respond({sources:[],includeVideo:false});
          if(path.endsWith('/library/scan/progress')) return respond({status:'idle'});
          if(path.endsWith('/cloud/settings')) return respond({serverUrl:'',suggestedUrls:[]});
          if(path.endsWith('/accounts')) {
            window.slAccountsFetches = (window.slAccountsFetches || 0) + 1;
            if (window.failAccountRead) return fail('账号刷新失败');
            return respond({accounts:window.slAccounts || []});
          }
          if(path.endsWith('/auth/logout')) {
            window.logoutCalls++;
            if (window.logoutOutcome==='error') return fail('退出失败');
            const {accountId}=JSON.parse(init.body);
            window.slAccounts=window.slAccounts.filter(a=>a.id!==accountId);
            return window.logoutOutcome==='missing' ? fail('已经退出','ACCOUNT_NOT_FOUND',404)
              : respond({accountId,loggedOut:true});
          }
          if(path.endsWith('/library/playlists')) return respond({playlists:[]});
          if(path.endsWith('/local/devices')) return respond({devices:[{id:'one',name:'DLNA 1'},{id:'two',name:'DLNA 2'}]});
          if(path.endsWith('/devices')) {
            if (window.failDeviceRead) return fail('音箱刷新失败');
            return respond({devices:window.slAccounts.map(a=>({id:'shared',accountId:a.id,name:'Speaker '+a.id}))});
          }
          if(path.includes('/player?')) {
            window.playerTargets.push(new URL(path,location.href).searchParams.get('accountId'));
            return respond({state:'idle'});
          }
          if(path.endsWith('/auth/qrcode')) {
            window.slQrStarts = (window.slQrStarts || 0) + 1;
            const qr=respond({accountId:'sample',loginUrl:'https://account.xiaomi.com/pass/serviceLogin?sid=mijia'});
            return window.delayQr ? new Promise(done=>{window.finishQr=()=>done(qr)}) : qr;
          }
          if(path.endsWith('/auth/poll')) {
            if (window.slPollHold) return new Promise(done=>{window.releaseSlPoll=val=>done(respond(val))});
            if (window.slPollFail) return Response.json({ok:false,error:'轮询失败'}, {status:500});
            return respond({state:'expired',message:'二维码已过期'});
          }
          if(path.endsWith('/auth/cancel')) {
            window.cancelledQr=JSON.parse(init.body).accountId;
            if (window.delayCancel) return new Promise(done=>{window.releaseLateCancel=()=>done(respond({}))});
            return respond({});
          }
          if(path.endsWith('/auth/password/start')) {
            return respond({status:'twofa_required',flowId:'pw-1',channel:'phone',maskedTarget:'188****0001',challengeSent:true,
              availableChannels:[{channel:'phone',label:'手机短信',maskedTarget:'188****0001'}]});
          }
          if(path.endsWith('/auth/password/verify')) {
            return Response.json({ok:false,error:'网关超时'}, {status:502});
          }
          if(path.endsWith('/auth/import')) {
            if (window.delayImport) {
              return new Promise(done=>{window.finishInFlightImport=()=>{window.slAccounts=[{id:'inflight',name:'InFlight Bound',loggedIn:true}]; done(respond({account:window.slAccounts[0]}));}});
            }
            window.slAccounts = [{id:'123456',name:'12****56',loggedIn:true}];
            return respond({account:window.slAccounts[0]});
          }
          if(path.includes('/tasks/rebuild-report?taskId=t&runId=report')) return new Response(window.reportBody || '/demo/files/仅本地.txt', {
            headers:{'Content-Type':'text/plain; charset=utf-8'}});
          if(path.endsWith('/accounts/login-qr/start')) return respond({flowId:'fixture',loginUrl:'https://account.xiaomi.com/pass/serviceLogin?sid=mijia'});
          if(path.includes('/accounts/login-qr/status?')) return fail('会话已失效','QR_FLOW_NOT_FOUND',404);
          if(path.endsWith('/state')) return respond({accounts:[{accountId:'a',nickname:'Test'},{accountId:'b',nickname:'Other'}],tasks:[],recentRuns:[
            {runId:'report', taskId:'t', accountId:'a', taskName:'Test', status:'succeeded', triggerType:'rebuild',
             message:'', localOnlyReportPath:'/demo/_history/report.txt', startedAt:1, finishedAt:2,
             downloadedCount:0, skippedCount:0, failedCount:0, bytesTransferred:0}],
            queue:{activeTaskId:null,queuedTaskIds:[]}, runHistoryLimit:30, inPlaceRebuildAvailable:true});
          if(path.endsWith('tasks/save')) {
            await new Promise(done=>setTimeout(done,20));
            return respond({ok:false,errorCode:'TASK_DIR_NOT_EMPTY',error:'目录非空'});
          }
          if(path.endsWith('tasks/rebuild/start')) {
            window.rebuildStarts++;
            return new Promise(done=>{window.answer=data=>done(respond(data));});
          }
          return respond({albums:[]});
        }, true)""")
        # Pointer/assistive activation need not focus the launcher before opening.
        js("""(window.__MICRO_APP_ENVIRONMENT__=true, localStorage.removeItem('xmhub-songloft-mode'),
               localStorage.removeItem('xmhub-songloft-speaker'), localStorage.setItem('xmhub-songloft-local-speaker','two'))""")
        focus('#open-songloft')
        press('Enter')
        cloud_toggle = 'button[aria-controls=sl-cloud-options]'
        wait(f'{select(cloud_toggle)}?.getAttribute("aria-expanded") === "false"')
        js(f'{select(cloud_toggle)}.click()')
        wait("!!q('#sl-bind-account-btn')")
        js("q('#sl-bind-account-btn').click()")
        check_focus('[data-testid=sl-login-dialog] .hg-modal-close-btn')
        wait("q('[data-testid=sl-login-dialog] [role=tablist]')?.querySelectorAll('[role=tab]').length === 4 && !q('[data-testid=sl-copy-auth-link]')")
        wait("q('[data-testid=sl-login-error]')?.textContent.includes('二维码已过期') && "
             "q('[data-testid=sl-login-error]').textContent.includes('刷新二维码')")
        press('Escape')
        wait("!q('[data-testid=sl-login-dialog]')")
        check_focus('#sl-bind-account-btn')
        wait("!q('.sl-form [role=alert]')")

        # The desktop host opens a tab and expands the fallback.
        js("void Object.assign(window, {delayQr:false, slQrStarts:0, slPollHold:true, releaseSlPoll:null})")
        js("q('#sl-bind-account-btn').click()")
        wait("!!q('[data-testid=sl-login-dialog]') && window.slQrStarts === 1")
        click_tab('登录方式', '跳转登录')
        wait("!!q('[data-testid=sl-redirect-panel]') && !q('[data-testid=sl-redirect-fallback]') && !!q('[data-testid=sl-open-auth-link]') && window.slQrStarts === 1")
        js("q('[data-testid=sl-open-auth-link]').click()")
        wait("window.slQrStarts === 2 && q('[data-testid=sl-redirect-fallback]')?.open && q('[data-testid=sl-redirect-panel]')?.textContent.includes('等待授权中')")
        wait("window.authNavigation.length === 1 && window.authNavigation[0][0] === 'tab'")
        wait("!!q('[data-testid=sl-auth-link-code]') && !!q('[data-testid=sl-open-auth-tab]') && !!q('[data-testid=sl-copy-auth-link]')")
        wait("typeof window.releaseSlPoll === 'function'")
        js("window.releaseSlPoll({state:'error',errorCode:'QR_HTTP_403',message:'小米账号服务拒绝了本次授权（HTTP 403）'})")
        wait("!q('[data-testid=sl-redirect-fallback]') && !q('[data-testid=sl-auth-link-code]') && !q('[data-testid=sl-copy-auth-link]') && q('[data-testid=sl-login-error]')?.textContent.includes('HTTP 403')")
        press('Escape')
        wait("!q('[data-testid=sl-login-dialog]')")
        js("void Object.assign(window, {slPollHold:false, releaseSlPoll:null})")

        js("window.delayQr=true")  # Cancel before the QR request returns.
        js("q('#sl-bind-account-btn').click()")
        wait("typeof window.finishQr==='function'")
        press('Escape')
        wait("q('.sl-form [role=status]')?.textContent.includes('已取消获取二维码')")
        js("window.finishQr()")
        wait("window.cancelledQr==='sample' && !q('[data-testid=sl-login-dialog]')")

        # Ambiguous password/2FA error refreshes the account list when closing the modal.
        js("void Object.assign(window, {delayQr:false, slAccounts:[], slAccountsFetches:0})")
        js("q('#sl-bind-account-btn').click()")
        wait("!!q('[data-testid=sl-login-dialog]')")
        click_tab('登录方式', '账号密码')
        wait("!!q('[data-testid=sl-pw-account-input]')")
        js("""(()=>{
          const set=(sel,v)=>{const el=q(sel); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(el,v); el.dispatchEvent(new Event('input',{bubbles:true}));};
          set('[data-testid=sl-pw-account-input]','13800138000');
          set('[data-testid=sl-pw-password-input]','secret');
        })()""")
        js("q('[data-testid=sl-pw-submit-btn]').click()")
        wait("!!q('[data-testid=sl-2fa-input]')")
        js("""(()=>{const el=q('[data-testid=sl-2fa-input]'); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(el,'123456'); el.dispatchEvent(new Event('input',{bubbles:true}));})()""")
        js("q('[data-testid=sl-2fa-submit-btn]').click()")
        wait("q('[data-testid=sl-login-error]')?.textContent.includes('登录结果未知')")
        js("void Object.assign(window, {slAccounts:[{id:'p2-acct',name:'P2 Bound',loggedIn:true}], slAccountsFetches:0})")
        press('Escape')
        wait("!q('[data-testid=sl-login-dialog]') && window.slAccountsFetches>=1 && q('.sl-form').textContent.includes('P2 Bound')")

        # A delayed cancellation notice from a left tab must not overwrite the new success notice.
        js("void Object.assign(window, {slAccounts:[], slPollFail:true, delayCancel:true, releaseLateCancel:null})")
        js("q('#sl-bind-account-btn').click()")
        wait("typeof window.releaseLateCancel==='function'")
        click_tab('登录方式', '导入登录凭据')
        wait("!!q('[data-testid=sl-import-uid-input]')")
        js("""(()=>{
          const set=(sel,v)=>{const el=q(sel); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(el,v); el.dispatchEvent(new Event('input',{bubbles:true}));};
          set('[data-testid=sl-import-uid-input]','123456');
          set('[data-testid=sl-import-passtoken-input]','tok-demo');
        })()""")
        js("q('[data-testid=sl-import-submit-btn]').click()")
        wait("!q('[data-testid=sl-login-dialog]') && q('.sl-form [role=status]')?.textContent.includes('小米账号已绑定')")
        js("window.releaseLateCancel()")
        js("new Promise(resolve=>setTimeout(resolve,80))")
        wait("q('.sl-form [role=status]')?.textContent.includes('小米账号已绑定') && q('.sl-form').textContent.includes('12****56')")
        js("void Object.assign(window, {slPollFail:false, delayCancel:false})")

        # Closing a pending import must refresh both the original form and a reopened settings panel.
        for reopen_settings in (False, True):
            js("void Object.assign(window, {slAccounts:[], slAccountsFetches:0, delayImport:true, finishInFlightImport:null})")
            js("q('#sl-bind-account-btn').click()")
            wait("!!q('[data-testid=sl-login-dialog]')")
            click_tab('登录方式', '导入登录凭据')
            wait("!!q('[data-testid=sl-import-uid-input]')")
            js("""(()=>{
              const set=(sel,v)=>{const el=q(sel); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(el,v); el.dispatchEvent(new Event('input',{bubbles:true}));};
              set('[data-testid=sl-import-uid-input]','654321');
              set('[data-testid=sl-import-passtoken-input]','tok-inflight');
            })()""")
            js("q('[data-testid=sl-import-submit-btn]').click()")
            wait("typeof window.finishInFlightImport==='function'")
            press('Escape')
            wait("!q('[data-testid=sl-login-dialog]')")
            if reopen_settings:
                js(f'{select(cloud_toggle)}.click()')
                wait("q('#sl-cloud-options').hidden && !q('#sl-bind-account-btn')")
                js(f'{select(cloud_toggle)}.click()')
                # The new form must finish reading the old list before the submit settles.
                wait("q('#sl-cloud-options:not([hidden])')?.innerText.includes('绑定音箱所属的小米账号')")
            js("void Object.assign(window, {slAccountsFetches:0})")
            js("window.finishInFlightImport()")
            wait("window.slAccountsFetches>=1 && q('#sl-cloud-options:not([hidden])')?.innerText.includes('InFlight Bound')")
        js("void Object.assign(window, {delayImport:false, finishInFlightImport:null})")

        # Remount the account form with LAN detection. Its popup fallback starts closed.
        js(f'{select(cloud_toggle)}.click()')
        wait("!q('#sl-bind-account-btn')")
        js("void Object.assign(window,{__MICRO_APP_ENVIRONMENT__:false,authNavigation:[]})")
        js(f'{select(cloud_toggle)}.click()')
        wait("!!q('#sl-bind-account-btn')")
        js("q('#sl-bind-account-btn').click()")
        wait("!!q('[data-testid=sl-login-dialog]')")
        click_tab('登录方式', '跳转登录')
        wait("!!q('[data-testid=sl-open-auth-link]')")
        js("q('[data-testid=sl-open-auth-link]').click()")
        wait("q('[data-testid=sl-redirect-fallback]')?.open === false && "
             "window.authNavigation.map(([kind])=>kind).join() === 'popup,navigate'")
        wait("!q('[data-testid=sl-redirect-fallback]') && q('[data-testid=sl-login-error]')?.textContent.includes('打开小米授权窗口')")
        press('Escape')
        check_focus('#sl-bind-account-btn')

        # Two accounts deliberately share a device id. Only the selected account's
        # logout should clear the saved cloud choice, even on failed list reads.
        speaker = '.sl-output-selector .hg-picker-trigger'
        confirm_logout = '[data-testid=sl-confirm-logout-btn]'
        saved = "localStorage.getItem('xmhub-songloft-speaker')"
        js("""(window.allAccounts=['a','b'].map(id=>({id,name:'Account '+id,loggedIn:true})),
               window.slAccounts=window.allAccounts,window.playerTargets=[],window.logoutCalls=0,
               q('.sl-toolbar > button').click())""")
        wait("!!q('#sl-logout-account-b')")
        click_tab('点歌台页面', '小米云播放')
        wait(f'{select(speaker)}?.textContent.includes("Speaker a")')
        for target, outcome, fail_reads in (('a', 'ok', True), ('b', 'ok', False), ('b', 'missing', True)):
            focus(speaker)
            press('Enter')
            wait("r.activeElement?.getAttribute('role') === 'listbox' && r.activeElement.textContent.includes('Speaker b')")
            press('End')
            press('Enter')
            wait(f"{saved} === JSON.stringify(['b','shared']) && {select(speaker)}.textContent.includes('Speaker b')")
            if outcome == 'missing':
                click_tab('点歌台页面', 'DLNA播放')
                wait(f'{select(speaker)}?.textContent.includes("DLNA 2")')
            click_tab('点歌台页面', '设置')
            wait(f'!!{select(cloud_toggle)}')
            js(f'{select(cloud_toggle)}.click()')
            logout = f'#sl-logout-account-{target}'
            wait(f'!!{select(logout)}')
            focus(logout)
            press('Enter')
            wait(f'!!{select(confirm_logout)}')
            if target == 'a':
                press('Escape')
                check_focus(logout)
                wait('window.logoutCalls === 0')
                press('Enter')
                wait(f'!!{select(confirm_logout)}')
            if target == 'b' and outcome == 'ok':
                js("window.logoutOutcome='error'")
                focus(confirm_logout)
                press('Enter')
                wait("!!q('[data-testid=sl-logout-error]') && !q('[data-testid=sl-confirm-logout-btn]').disabled")
                wait(f"{saved} === JSON.stringify(['b','shared']) && !!{select(logout)}")
            js(f'void Object.assign(window,{{logoutOutcome:"{outcome}",playerTargets:[],'
               f'failAccountRead:{json.dumps(fail_reads)},failDeviceRead:{json.dumps(fail_reads)}}})')
            focus(confirm_logout)
            press('Enter')
            check_focus('#sl-bind-account-btn')
            other = 'a' if target == 'b' else 'b'
            wait(f'!{select(logout)} && !!q("#sl-logout-account-{other}") && !{select(confirm_logout)}')
            if fail_reads:
                wait("q('#sl-cloud-options [role=alert]')?.textContent.includes('账号刷新失败')")
                js(f'{select(cloud_toggle)}.click()')
                wait("!q('#sl-bind-account-btn')")
                js(f'{select(cloud_toggle)}.click()')
                wait("q('#sl-cloud-options [role=alert]')?.textContent.includes('账号刷新失败')")
                wait(f'!{select(logout)} && !!q("#sl-logout-account-{other}")')
            wait(f"{saved} === " + ("null" if target == 'b' else "JSON.stringify(['b','shared'])"))
            click_tab('点歌台页面', '小米云播放')
            if fail_reads:
                wait("q('.sl-player [role=alert]')?.textContent.includes('音箱刷新失败')")
            wait(f'{select(speaker)}?.textContent.includes("Speaker {other}") && window.playerTargets.includes("{other}")')
            assert not js(f'window.playerTargets.includes("{target}")'), 'queried a logged-out speaker'
            # A later successful read includes the bound-again account, but must not reselect it.
            js("""(window.failAccountRead=false,window.failDeviceRead=false,window.slAccounts=window.allAccounts,
                   q('.sl-toolbar > button').click())""")
            focus(speaker)
            press('Enter')
            wait("r.activeElement?.getAttribute('role') === 'listbox' && r.activeElement.querySelectorAll('[role=option]').length === 2")
            press('Escape')
            check_focus(speaker)
            wait(f'{select(speaker)}.textContent.includes("Speaker {other}")')
        click_tab('点歌台页面', 'DLNA播放')
        wait(f'{select(speaker)}?.textContent.includes("DLNA 2") && localStorage.getItem("xmhub-songloft-local-speaker")==="two"')
        js("window.__MICRO_APP_ENVIRONMENT__=true")

        for control, move_away in (('[data-testid=nvr-mode-demo-option-continuous]', True),
                                   ('.nvr-motion-sensitivity [role=radio][aria-checked=true]', False)):
            focus(trigger)
            press('Enter')
            wait(f'!!{select(control)}')
            focus(control)
            press('Enter' if move_away else 'ArrowRight')
            check_focus(trigger)
            wait(f'{select(trigger)}.getAttribute("aria-busy")==="true"')
            if move_away:
                focus('#open-backup')
            js('window.answer({camera:{id:"demo",recordingMode:"continuous"}})' if move_away else
               'window.answer({ok:false,error:"Busy fixture"})')
            wait(f'!{select(trigger)}.hasAttribute("aria-busy")')
            check_focus('#open-backup' if move_away else trigger)
            if not move_away:
                wait('!!q(".nvr-mode-error button")')
                press('Tab')
                check_focus('.nvr-mode-error button')

        js('q("#open-backup").click()')
        add = '[data-testid=mcb-add-task-btn]'
        wait(f'{select(add)}?.getAttribute("aria-label")==="新建备份任务"')
        # A filtered account keeps the accent border when expanded or keyboard-focused.
        account_filter = '[data-testid=mcb-account-filter-trigger]'
        wait(f'!!{select(account_filter)}')
        focus(account_filter)
        press('Enter')
        wait("!!q('[data-testid=mcb-account-filter-option-a]')")
        js("q('[data-testid=mcb-account-filter-option-a]').click()")
        wait("!!q('.mcb-account-picker.is-filtered')")
        accent_border = (f'getComputedStyle({select(account_filter)}).borderTopColor === '
                         'getComputedStyle(q(".mcb-account-picker-icon")).color')
        for theme in ('dark', 'light'):
            js(f'(r.host || document.documentElement).dataset.theme="{theme}"')
            focus(account_filter)
            press('Enter')
            wait(f'{select(account_filter)}.matches(".is-open") && {accent_border}')
            press('Escape')
            check_focus(account_filter)
            wait(f'{select(account_filter)}.matches(":focus-visible:not(.is-open)") && {accent_border}')
        click_tab('小米云备份视图', '运行记录')
        limit = '[data-testid=mcb-runs-limit-picker-trigger]'
        wait(f'!!{select(limit)}')
        # In the desktop app an anchor click is not a download receipt.
        report = '[data-testid=mcb-rebuild-report-report]'
        wait(f'{select(report)}?.textContent === "查看清单"')
        js("""(document.execCommand=()=>false, Object.defineProperty(navigator,'clipboard',{configurable:true,value:{
          writeText:async text=>{window.reportCopied=text;throw new Error('clipboard unavailable');}}}),true)""")
        js(f'{select(report)}.click()')
        area = 'textarea[aria-label="仅本地存在文件路径"]'
        wait(f'{select(area)}?.value === "/demo/files/仅本地.txt"')
        js("Array.from(r.querySelectorAll('button')).find(b=>b.textContent==='复制清单').click()")
        wait(f'window.reportCopied === {select(area)}.value && r.activeElement === {select(area)} && '
             f'{select(area)}.selectionEnd - {select(area)}.selectionStart === {select(area)}.value.length')
        # Crossing the table/list breakpoint must not dismiss the preview or restore focus to a hidden duplicate.
        cdp.call('Emulation.setDeviceMetricsOverride', {'width':600, 'height':840, 'deviceScaleFactor':1, 'mobile':False})
        wait(f'!!q(".mcb-runs-list-view") && r.querySelectorAll({json.dumps(report)}).length === 1 && !!{select(area)}')
        press('Escape')
        check_focus(report)
        cdp.call('Emulation.setDeviceMetricsOverride', {'width':1000, 'height':840, 'deviceScaleFactor':1, 'mobile':False})
        wait(f'!!q(".mcb-runs-table-view") && r.querySelectorAll({json.dumps(report)}).length === 1')
        # 140 multibyte UTF-8 lines (~2,068 bytes/line = 289,520 bytes > 256 KiB) keep
        # full 256 KiB partial-line truncation coverage without a 20,000-line textarea layout stall.
        js("window.reportBody=('/demo/' + '仅本地目录/'.repeat(128) + '仅本地.txt\\n').repeat(140)")
        js(f'{select(report)}.click()')
        wait(f'{select(area)}?.value.endsWith("\\n") && window.reportBody.startsWith({select(area)}.value) && '
             f'{select(area)}.value.length < window.reportBody.length && '
             f'new TextEncoder().encode({select(area)}.value).length <= 256 * 1024 && !!q("[role=dialog]")')
        js("Array.from(r.querySelectorAll('button')).find(b=>b.textContent==='复制已显示路径').click()")
        wait(f'window.reportCopied === {select(area)}.value && !!{select(area)}.value.length')
        press('Escape')
        check_focus(report)
        focus(limit)
        press('Enter')
        press('End')
        press('Enter')
        wait(f'{select(limit)}.getAttribute("aria-busy")==="true"')
        check_focus(limit)
        js('window.answer({runHistoryLimit:100,recentRuns:[],deletedCount:0})')
        wait(f'{select(limit)}.textContent.includes("100")')
        check_focus(limit)
        click_tab('小米云备份视图', '备份任务')
        wait(f'!!{select(add)} && !{select(add)}.disabled')
        js(f'{select(add)}.click()')
        save = '[data-testid=mcb-task-save-btn]'
        wait(f'!!{select(save)} && !{select(save)}.disabled')
        js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
        focus(save)
        press('Enter')
        check_focus('[data-testid=mcb-task-save-error]')
        press('Tab')
        check_focus('[data-testid=mcb-task-error-browse-btn]')
        launch = '[data-testid=mcb-task-rebuild-btn]'
        focus(launch)
        press('Enter')
        dialog = '[data-testid=mcb-rebuild-dialog]'
        confirm = '[data-testid=mcb-rebuild-confirm]'
        checkbox = '[data-testid=mcb-rebuild-explicit-confirm]'
        wait(f'!!{select(dialog)} && {select(confirm)}.disabled')
        js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
        focus(checkbox)
        press(' ')
        wait(f'{select(checkbox)}.checked && !{select(confirm)}.disabled')
        press('Escape')
        check_focus(launch)
        wait(f'!{select(dialog)} && window.rebuildStarts === 0')

        # Leaving configuration must discard the confirmation; only an explicit
        # new confirmation may create a task. While awaiting the receipt, the
        # dialog cannot be dismissed or submitted a second time.
        press('Enter')
        wait(f'!!{select(dialog)} && !{select(checkbox)}.checked && {select(confirm)}.disabled')
        js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
        focus(checkbox)
        press(' ')
        wait(f'{select(checkbox)}.checked && !{select(confirm)}.disabled')
        focus(confirm)
        press('Enter')
        wait(f'window.rebuildStarts === 1 && {select(confirm)}.disabled && {select(checkbox)}.disabled')
        press('Escape')
        wait(f'!!{select(dialog)} && window.rebuildStarts === 1')
        js('window.answer({taskId:"fixture",queued:true})')
        wait(f'!{select(dialog)} && !q("[data-testid=mcb-task-dialog]") && window.rebuildStarts === 1')

        # On a phone the first click only prepares a link. Expiry must offer that same action again.
        js("q('#open-songloft').click()")
        wait("!q('.mcb-workbench')")
        cdp.call('Emulation.setDeviceMetricsOverride', {'width':375, 'height':812, 'deviceScaleFactor':1, 'mobile':True})
        js("""(window.__MICRO_APP_ENVIRONMENT__=false, window.authNavigation=[],
               document.querySelector('meta[name=plugin-base-path]').content='/plugin/u10001/xmhubmicloudbackup',
               q('#open-backup').click())""")
        wait("!!q('[aria-label=小米云备份视图]')")
        click_tab('小米云备份视图', '小米账号')
        wait("!!q('[data-testid=mcb-add-account-btn]')")
        js("q('[data-testid=mcb-add-account-btn]').click()")
        wait("!!q('[data-testid=mcb-login-dialog]')")
        click_tab('登录方式', '跳转登录')
        action = '[data-testid=mcb-open-auth-link]'
        wait(f'{select(action)}?.textContent === "获取授权链接" && !q("[data-testid=mcb-open-auth-tab]")')
        js(f'{select(action)}.click()')
        wait("q('[data-testid=mcb-redirect-fallback]')?.open && window.authNavigation.length === 0")
        js("q('[data-testid=mcb-open-auth-tab]').click()")
        wait("window.authNavigation.length === 1 && window.authNavigation[0][0] === 'tab'")
        wait("!q('[data-testid=mcb-redirect-fallback]') && q('[data-testid=mcb-login-error]')?.textContent.includes('获取授权链接')")
        wait(f'{select(action)}.textContent === "获取授权链接" && !{select(action)}.disabled')
        press('Escape')
        wait('!q("[data-testid=mcb-login-dialog]")')
        cdp.call('Emulation.setDeviceMetricsOverride', {'width':1000, 'height':840, 'deviceScaleFactor':1, 'mobile':False})

        # 1. Shared useModalKeyboardFocus fallback recovery (disable, unmount, all-disabled + Tab, nested safety)
        js('q("#open-recovery-modal").click()')
        wait('!!q("[data-testid=recovery-dialog]")')
        js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
        focus('[data-testid=rec-a]')
        press('Enter')
        check_focus('[data-testid=rec-b]')
        press('Enter')
        check_focus('[data-testid=rec-c]')
        press('Enter')
        check_focus('[data-testid=recovery-dialog]')
        press('Tab')
        check_focus('[data-testid=recovery-dialog]')
        js('q("#rec-reenable").click()')
        wait('!q("[data-testid=rec-c]").disabled')
        press('Tab')
        check_focus('[data-testid=recovery-dialog] .hg-modal-close-btn')
        focus('[data-testid=recovery-dialog]')
        press('Tab', shift=True)
        check_focus('[data-testid=rec-open-nested]')
        press('Enter')
        wait('!!q("[data-testid=recovery-nested-dialog]")')
        focus('[data-testid=rec-nested-btn]')
        press('Escape')
        wait('!q("[data-testid=recovery-nested-dialog]")')
        press('Escape')
        wait('!q("[data-testid=recovery-dialog]")')
        check_focus('#open-recovery-modal')

        # 2. BatchManageTasksModal explicit focus handoffs
        js("""(() => {
          window.__origFetchForFocusCheck = window.fetch;
          window.fetch = (url) => {
            const u = String(url);
            if (u.includes('/api/tasks/run')) {
              return new Promise(resolve => { window.resolveBatchRun = resolve; });
            }
            return Promise.resolve(new Response(JSON.stringify({ok:true, data:{}}), {status:200, headers:{'Content-Type':'application/json'}}));
          };
          return true;
        })()""")
        js('q("#open-batch-modal").click()')
        wait('!!q("[data-testid=mcb-batch-tasks-dialog]")')
        focus('[data-testid=mcb-batch-select-all]')
        press('Enter')
        check_focus('[data-testid=mcb-batch-clear-all]')
        press('Enter')
        check_focus('[data-testid=mcb-batch-select-all]')
        press('Enter')
        check_focus('[data-testid=mcb-batch-clear-all]')
        focus('[data-testid=mcb-batch-verify]')
        press('Enter')
        wait('!!q("[data-testid=mcb-batch-verify-panel]")')
        check_focus('[data-testid=mcb-batch-verify-panel] button')
        press('Enter')
        wait('!q("[data-testid=mcb-batch-verify-panel]")')
        check_focus('[data-testid=mcb-batch-verify]')
        focus('[data-testid=mcb-batch-delete]')
        press('Enter')
        wait('!!q("[data-testid=mcb-batch-delete-panel]")')
        check_focus('[data-testid=mcb-batch-delete-panel] button')
        press('Enter')
        wait('!q("[data-testid=mcb-batch-delete-panel]")')
        check_focus('[data-testid=mcb-batch-delete]')
        focus('[data-testid=mcb-batch-run]')
        press('Enter')
        wait('q("[data-testid=mcb-batch-run]").disabled')
        check_focus('[data-testid=mcb-batch-tasks-dialog]')
        js("""(() => {
          const resolve1 = window.resolveBatchRun;
          window.resolveBatchRun = null;
          resolve1(new Response(JSON.stringify({ok:false, error:'任务被拒绝'}), {status:400, headers:{'Content-Type':'application/json'}}));
          return true;
        })()""")
        wait('!!window.resolveBatchRun')
        js("""(() => {
          const resolve2 = window.resolveBatchRun;
          window.resolveBatchRun = null;
          resolve2(new Response(JSON.stringify({ok:true, data:{queued:true}}), {status:200, headers:{'Content-Type':'application/json'}}));
          return true;
        })()""")
        wait('!!q("[data-testid=mcb-batch-errors]")')
        check_focus('[data-testid=mcb-batch-errors] button')
        press('Enter')
        wait('!q("[data-testid=mcb-batch-errors]")')
        check_focus('[data-testid=mcb-batch-run]')
        press('Escape')
        wait('!q("[data-testid=mcb-batch-tasks-dialog]")')

        # 3. AccountLoginModal (CAPTCHA -> 2FA channel selector / send -> 2FA input -> device_push cooldown) & E2eeUnlockModal
        js("""(() => {
          window.mcbLoginStep = 0;
          window.fetch = (url, init) => {
            const u = String(url);
            const ok = data => Promise.resolve(new Response(JSON.stringify({ok:true, ...data}), {status:200, headers:{'Content-Type':'application/json'}}));
            if (u.includes('/api/accounts/login-qr/start')) return ok({flowId:'qr1', status:'waiting', qrDataUrl:'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7', timeoutSec:60});
            if (u.includes('/api/accounts/login-password/start')) {
              window.mcbLoginStep += 1;
              if (window.mcbLoginStep === 1) {
                return ok({status:'captcha_required', flowId:'pw1', captchaDataUrl:'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7'});
              }
              return ok({
                status:'twofa_required', flowId:'pw1', channel:'phone', maskedTarget:'138****0000',
                challengeSent:false, availableChannels:[
                  {channel:'phone', label:'手机短信', maskedTarget:'138****0000'},
                  {channel:'device_push', label:'小米设备', devices:['Xiaomi 14']},
                ]
              });
            }
            if (u.includes('/api/accounts/login-password/twofa-select')) {
              const body = JSON.parse(init?.body || '{}');
              if (body.channel === 'device_push') {
                return ok({
                  status:'twofa_required', flowId:'pw1', channel:'device_push', devices:['Xiaomi 14'],
                  challengeSent:true, resendCooldownSec:30, availableChannels:[
                    {channel:'phone', label:'手机短信', maskedTarget:'138****0000'},
                    {channel:'device_push', label:'小米设备', devices:['Xiaomi 14']},
                  ]
                });
              }
              return ok({
                status:'twofa_required', flowId:'pw1', channel:'phone', maskedTarget:'138****0000',
                challengeSent:true, resendCooldownSec:30, availableChannels:[
                  {channel:'phone', label:'手机短信', maskedTarget:'138****0000'},
                  {channel:'device_push', label:'小米设备', devices:['Xiaomi 14']},
                ]
              });
            }
            if (u.includes('/api/accounts/e2ee/push')) return ok({pushed:true});
            return ok({});
          };
          return true;
        })()""")
        js('q("#open-login-modal").click()')
        wait('!!q("[data-testid=mcb-login-dialog]")')
        js('q("[aria-label=登录方式]").querySelectorAll("button")[1].click()')
        wait('!!q("[data-testid=mcb-pw-account-input]")')
        js("""(() => {
          const setVal = (sel, val) => {
            const el = q(sel);
            Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, val);
            el.dispatchEvent(new Event('input', {bubbles:true}));
          };
          setVal('[data-testid=mcb-pw-account-input]', 'user@example.com');
          setVal('[data-testid=mcb-pw-password-input]', 'secret123');
          return true;
        })()""")
        wait('!q("[data-testid=mcb-pw-submit-btn]").disabled')
        focus('[data-testid=mcb-pw-submit-btn]')
        press('Enter')
        wait('!!q("[data-testid=mcb-captcha-input]") && !q("[data-testid=mcb-captcha-input]").disabled')
        check_focus('[data-testid=mcb-captcha-input]')
        js("""(() => {
          const el = q('[data-testid=mcb-captcha-input]');
          Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, 'ABCD');
          el.dispatchEvent(new Event('input', {bubbles:true}));
          return true;
        })()""")
        wait('!q("[data-testid=mcb-pw-submit-btn]").disabled')
        focus('[data-testid=mcb-pw-submit-btn]')
        press('Enter')
        wait('!!q("[aria-label=安全验证方式]")')
        check_focus('[aria-label=安全验证方式] [tabindex="0"]')
        focus('[data-testid=mcb-2fa-send-btn]')
        press('Enter')
        wait('!!q("[data-testid=mcb-2fa-input]") && !q("[data-testid=mcb-2fa-input]").disabled')
        check_focus('[data-testid=mcb-2fa-input]')
        # Switch to device_push and send -> resend button is in cooldown, focus moves to 取消
        js('q("[aria-label=安全验证方式]").querySelectorAll("button")[1].click()')
        wait('!!q("[data-testid=mcb-2fa-send-btn]")')
        focus('[data-testid=mcb-2fa-send-btn]')
        press('Enter')
        wait('!!q("[data-testid=mcb-2fa-resend-btn]") && q("[data-testid=mcb-2fa-resend-btn]").disabled')
        check_focus('.xiaomi-login-actions > button:first-child')
        press('Escape')
        wait('!q("[data-testid=mcb-login-dialog]")')

        js('q("#open-e2ee-modal").click()')
        wait('!!q("[data-testid=mcb-e2ee-dialog]")')
        focus('[data-testid=mcb-e2ee-push-btn]')
        press('Enter')
        wait('q("[data-testid=mcb-e2ee-push-btn]").textContent.includes("重新推送")')
        check_focus('[data-testid=mcb-e2ee-code-input]')
        press('Escape')
        wait('!q("[data-testid=mcb-e2ee-dialog]")')

        # 4. Delayed async state transitions must respect deliberate user focus moves (Shift+Tab to close button)
        js("""(() => {
          window.resolveDelayedE2ee = null;
          window.resolveDelayedLogin = null;
          window.fetch = (url) => {
            const u = String(url);
            const ok = data => Promise.resolve(new Response(JSON.stringify({ok:true, ...data}), {status:200, headers:{'Content-Type':'application/json'}}));
            if (u.includes('/api/accounts/login-qr/start')) return ok({flowId:'qr2', status:'waiting', qrDataUrl:'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7', timeoutSec:60});
            if (u.includes('/api/accounts/e2ee/push')) {
              return new Promise(resolve => { window.resolveDelayedE2ee = () => resolve(new Response(JSON.stringify({ok:true, pushed:true}), {status:200, headers:{'Content-Type':'application/json'}})); });
            }
            if (u.includes('/api/accounts/login-password/start')) {
              return new Promise(resolve => { window.resolveDelayedLogin = () => resolve(new Response(JSON.stringify({ok:true, status:'captcha_required', flowId:'pw2', captchaDataUrl:'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7'}), {status:200, headers:{'Content-Type':'application/json'}})); });
            }
            return ok({});
          };
          return true;
        })()""")
        # 4a. E2eeUnlockModal: user Shift+Tabs to close button while push is pending -> stays on close -> Enter closes
        js('q("#open-e2ee-modal").click()')
        wait('!!q("[data-testid=mcb-e2ee-dialog]")')
        focus('[data-testid=mcb-e2ee-push-btn]')
        press('Enter')
        wait('!!window.resolveDelayedE2ee && q("[data-testid=mcb-e2ee-push-btn]").disabled')
        check_focus('[data-testid=mcb-e2ee-code-input]')
        press('Tab', shift=True)
        check_focus('[data-testid=mcb-e2ee-dialog] .hg-modal-close-btn')
        js('(() => { window.resolveDelayedE2ee(); window.resolveDelayedE2ee = null; return true; })()')
        wait('q("[data-testid=mcb-e2ee-push-btn]").textContent.includes("重新推送") && !q("[data-testid=mcb-e2ee-push-btn]").disabled')
        js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
        check_focus('[data-testid=mcb-e2ee-dialog] .hg-modal-close-btn')
        press('Enter')
        wait('!q("[data-testid=mcb-e2ee-dialog]")')

        # 4b. AccountLoginModal: user moves focus to close button while password submit is pending -> stays on close -> Enter closes
        js('q("#open-login-modal").click()')
        wait('!!q("[data-testid=mcb-login-dialog]")')
        js('q("[aria-label=登录方式]").querySelectorAll("button")[1].click()')
        wait('!!q("[data-testid=mcb-pw-account-input]")')
        js("""(() => {
          const setVal = (sel, val) => {
            const el = q(sel);
            Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, val);
            el.dispatchEvent(new Event('input', {bubbles:true}));
          };
          setVal('[data-testid=mcb-pw-account-input]', 'user@example.com');
          setVal('[data-testid=mcb-pw-password-input]', 'secret123');
          return true;
        })()""")
        wait('!q("[data-testid=mcb-pw-submit-btn]").disabled')
        focus('[data-testid=mcb-pw-submit-btn]')
        press('Enter')
        wait('!!window.resolveDelayedLogin && q("[data-testid=mcb-pw-submit-btn]").disabled')
        js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
        focus('[data-testid=mcb-login-dialog] .hg-modal-close-btn')
        check_focus('[data-testid=mcb-login-dialog] .hg-modal-close-btn')
        js('(() => { window.resolveDelayedLogin(); window.resolveDelayedLogin = null; return true; })()')
        wait('!!q("[data-testid=mcb-captcha-input]") && !q("[data-testid=mcb-captcha-input]").disabled')
        js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
        check_focus('[data-testid=mcb-login-dialog] .hg-modal-close-btn')
        press('Enter')
        wait('!q("[data-testid=mcb-login-dialog]")')
        js('(() => { if (window.__origFetchForFocusCheck) { window.fetch = window.__origFetchForFocusCheck; delete window.__origFetchForFocusCheck; } return true; })()')
        # 5. Songloft ReorderList async save focus retention (ShadowRoot + Document)
        #    and filtered vs unfiltered search live region announcements.
        js('q("#open-reorder-focus").click()')
        wait('!!q("[data-testid=sl-reorder-fixture] button[aria-label=\\"下移《第一首》\\"]")')
        js('q("[data-testid=sl-reorder-fixture] button[aria-label=\\"下移《第一首》\\"]").focus()')
        js('q("[data-testid=sl-reorder-fixture] button[aria-label=\\"下移《第一首》\\"]").click()')
        wait('typeof window.finishReorder === "function" && q("[data-testid=sl-reorder-fixture] button[aria-label=\\"下移《第一首》\\"]").disabled')
        js('document.getElementById("sl-reorder-host-btn").focus()')
        wait('document.activeElement?.id === "sl-reorder-host-btn"')
        js('(() => { window.finishReorder(); window.finishReorder = null; return true; })()')
        wait('!q("[data-testid=sl-reorder-fixture] button[aria-label=\\"下移《第一首》\\"]").disabled && q("[data-testid=sl-reorder-fixture] li:nth-child(2)").textContent.includes("第一首")')
        js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
        assert js('document.activeElement?.id') == 'sl-reorder-host-btn', (
            f'Async reorder stole focus from external host button in {filename}'
        )
        # When focus is genuinely lost during async save, boundary fallback still restores focus.
        js('q("[data-testid=sl-reorder-fixture] button[aria-label=\\"上移《第一首》\\"]").focus()')
        js('q("[data-testid=sl-reorder-fixture] button[aria-label=\\"上移《第一首》\\"]").click()')
        wait('typeof window.finishReorder === "function" && q("[data-testid=sl-reorder-fixture] button[aria-label=\\"上移《第一首》\\"]").disabled')
        js('(() => { window.finishReorder(); window.finishReorder = null; return true; })()')
        wait('!q("[data-testid=sl-reorder-fixture] button[aria-label=\\"下移《第一首》\\"]").disabled && q("[data-testid=sl-reorder-fixture] li:nth-child(1)").textContent.includes("第一首")')
        js('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
        check_focus('[data-testid=sl-reorder-fixture] button[aria-label="下移《第一首》"]')

        # Filtered vs unfiltered live region announcements in Songloft LibraryManager / Tracks.
        js("""(() => {
          window.__origFetchForReorderLive = window.fetch;
          let playlistSongs = [
            { id: 1, title: '晴天', artist: 'A' },
            { id: 2, title: '晨光', artist: 'B' },
            { id: 3, title: '夜曲A', artist: 'C' },
            { id: 4, title: '星河', artist: 'D' },
            { id: 5, title: '夜曲B', artist: 'E' },
          ];
          const ok = (body) => Promise.resolve(Response.json({ ok: true, ...body }));
          window.fetch = (input, init) => {
            const url = new URL(typeof input === 'string' ? input : input.url, location.origin);
            const path = url.pathname;
            if (path.endsWith('/local/state')) {
              return ok({ running: true, libraryPath: '/music' });
            }
            if (path.endsWith('/devices') || path.endsWith('/local/devices')) {
              return ok({ devices: [{ id: 'spk1', name: '测试音箱' }] });
            }
            if (path.endsWith('/player') || path.endsWith('/local/player')) {
              return ok({ state: 'idle' });
            }
            if (path.endsWith('/library/playlists')) {
              return ok({ libraryId: 1, playlists: [{ id: 1, name: '我的歌单', count: playlistSongs.length, isLibrary: true }] });
            }
            if (path.endsWith('/library/songs')) {
              const qStr = (url.searchParams.get('q') || '').trim();
              const matched = qStr ? playlistSongs.filter(s => s.title.includes(qStr) || s.artist.includes(qStr)) : [...playlistSongs];
              return ok({ songs: matched, total: matched.length });
            }
            if (path.endsWith('/library/songs/move')) {
              const body = JSON.parse(String(init?.body || '{}'));
              const moved = playlistSongs.find(s => s.id === body.songId);
              const rest = playlistSongs.filter(s => s.id !== body.songId);
              const anchor = rest.findIndex(s => s.id === (body.beforeId ?? body.afterId));
              if (moved && anchor !== -1) {
                rest.splice(anchor + (body.afterId !== undefined ? 1 : 0), 0, moved);
                playlistSongs = rest;
              }
              return ok({ ok: true });
            }
            return ok({});
          };
          return true;
        })()""")
        js('q("#open-songloft").click()')
        wait('q(".sl-library .sl-tracks")?.children.length === 5')
        js('Array.from(q(".sl-library").querySelectorAll("button")).find(b => b.textContent.includes("编辑列表")).click()')
        wait('!!q(".sl-library button[aria-label=\\"上移《晨光》\\"]")')
        js('q(".sl-library button[aria-label=\\"上移《晨光》\\"]").click()')
        wait('q(".sl-library p.hg-sr-only[role=status]")?.textContent === "已将《晨光》移至第 1 位，共 5 首"')
        js("""(() => {
          const input = q('.sl-library input[aria-label="搜索歌曲"]');
          Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, '夜曲');
          input.dispatchEvent(new Event('input', { bubbles: true }));
          return true;
        })()""")
        js('q(".sl-library form[role=search] button[type=submit]").click()')
        wait('q(".sl-library .sl-tracks")?.children.length === 2 && !!q(".sl-library button[aria-label=\\"上移《夜曲B》\\"]")')
        js('q(".sl-library button[aria-label=\\"上移《夜曲B》\\"]").click()')
        wait('q(".sl-library p.hg-sr-only[role=status]")?.textContent === "《夜曲B》已移至当前搜索结果第 1 位，共 2 条结果"')
        js('(() => { if (window.__origFetchForReorderLive) { window.fetch = window.__origFetchForReorderLive; delete window.__origFetchForReorderLive; } return true; })()')
        cdp.call('Emulation.setDeviceMetricsOverride', {'width':1280, 'height':700, 'deviceScaleFactor':1, 'mobile':False})
        # Desktop WorkbenchShell long-list SkipLink regression (Document + ShadowRoot):
        # activating SkipLink via Enter must focus main#main-content without obscuring the
        # first status strip ("受管端口 / 通道") behind the sticky .hg-topbar, both from top
        # and after scrolling down the independent .hg-desktop-scrollport container.
        js("(window.__MICRO_APP_ENVIRONMENT__=true, q('#open-workbench-shell').click())")
        wait("!!q('[data-testid=standalone-workbench-qbittorrent] > .hg-desktop-scrollport[data-hg-scroll-container=true]')")
        wait("(()=>{const sc=q('.hg-desktop-scrollport');return !!sc && sc.scrollHeight > sc.clientHeight + 200;})()")
        focus('.hg-skip-link')
        press('Enter')
        check_focus('main#main-content')
        wait("""(()=>{
          const sc=q('.hg-desktop-scrollport'), topbar=q('.hg-topbar'), strip=q('[data-testid=workbench-status-strip]');
          if(!sc||!topbar||!strip)return false;
          const sr=strip.getBoundingClientRect(), tr=topbar.getBoundingClientRect(), cr=sc.getBoundingClientRect();
          return sr.height > 10 && sr.top >= tr.bottom - 1 && sr.bottom <= cr.bottom + 1;
        })()""")
        # Scroll deep into the long list, then activate SkipLink again: scrollport must return
        # so the status strip is visible below the sticky topbar rather than hidden under it.
        js("(()=>{const sc=q('.hg-desktop-scrollport');sc.scrollTop=480;return sc.scrollTop >= 400;})()")
        focus('.hg-skip-link')
        press('Enter')
        check_focus('main#main-content')
        wait("""(()=>{
          const sc=q('.hg-desktop-scrollport'), topbar=q('.hg-topbar'), strip=q('[data-testid=workbench-status-strip]');
          if(!sc||!topbar||!strip)return false;
          const sr=strip.getBoundingClientRect(), tr=topbar.getBoundingClientRect(), cr=sc.getBoundingClientRect();
          return sr.height > 10 && sr.top >= tr.bottom - 1 && sr.bottom <= cr.bottom + 1;
        })()""")
        # Verify SkipLink uses a WCAG AA (>=4.5:1) background token in both light and dark themes.
        wait("!!(r instanceof ShadowRoot ? r.host : document.documentElement) && !!q('.hg-skip-link')")
        contrast = js("""(()=>{
          const host = r instanceof ShadowRoot ? r.host : document.documentElement;
          const link = q('.hg-skip-link');
          const parseRgb = s => (s.match(/\\d+/g)||[]).slice(0,3).map(Number);
          const lum = ([R,G,B]) => [R,G,B].map(v=>{v/=255;return v<=0.03928?v/12.92:((v+0.055)/1.055)**2.4;})
            .reduce((a,v,i)=>a+v*[0.2126,0.7152,0.0722][i],0);
          const ratio = (a,b) => {const la=lum(a),lb=lum(b);return (Math.max(la,lb)+0.05)/(Math.min(la,lb)+0.05);};
          const prev = host.getAttribute('data-theme');
          try {
            host.setAttribute('data-theme','light');
            const csL = getComputedStyle(link);
            const light = ratio(parseRgb(csL.color), parseRgb(csL.backgroundColor));
            host.setAttribute('data-theme','dark');
            const csD = getComputedStyle(link);
            const dark = ratio(parseRgb(csD.color), parseRgb(csD.backgroundColor));
            return {light, dark};
          } finally {
            if(prev===null) host.removeAttribute('data-theme'); else host.setAttribute('data-theme', prev);
          }
        })()""")
        assert contrast['light'] >= 4.5 and contrast['dark'] >= 4.5, (
            f'SkipLink contrast below WCAG AA 4.5:1 ({filename}): {contrast!r}'
        )


def check_picker_interactions(cdp: CDPClient, repo_root: Path, fixture_dir: Path, fixture_url: str) -> None:
    """Exercise production components in a standalone DOM and managed-plugin ShadowRoot concurrently."""
    fixture_dir.mkdir()
    for filename in ('document.html', 'shadow.html'):
        (fixture_dir / filename).write_text(
            '<meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<meta name="plugin-base-path" content=""><link rel="icon" href="data:,">'
            '<body><script src="fixture.js"></script>', encoding='utf-8')

    def _build_fixture() -> None:
        with (fixture_dir / 'fixture.js').open('wb') as bundle:
            subprocess.run(['node', '-e', "require('esbuild').buildSync({stdin:{contents:"
                            "require('fs').readFileSync(0,'utf8'),loader:'tsx',resolveDir:process.cwd()},"
                            "bundle:true,loader:{'.css':'text','.svg':'dataurl'},jsx:'automatic',define:"
                            "{'process.env.NODE_ENV':'\\\"production\\\"'}})"],
                           cwd=repo_root, input=FIXTURE.encode(), stdout=bundle, check=True)

    with ExitStack() as stack:
        shadow_root = Path(stack.enter_context(
            tempfile.TemporaryDirectory(prefix='picker-shadow-', ignore_cleanup_errors=True)
        ))
        with ThreadPoolExecutor(max_workers=2) as pool:
            build_future = pool.submit(_build_fixture)
            shadow_cdp = _launch_chromium(find_chromium_binary(), shadow_root, stack)
            build_future.result()

            doc_future = pool.submit(_run_picker_pass, cdp, 'document.html', fixture_url)
            shadow_future = pool.submit(_run_picker_pass, shadow_cdp, 'shadow.html', fixture_url)

            failures: list[tuple[str, BaseException]] = []
            for label, fut in (('document.html', doc_future), ('shadow.html', shadow_future)):
                try:
                    fut.result()
                except BaseException as exc:  # noqa: BLE001 - aggregate all worker failures
                    failures.append((label, exc))

        if shadow_cdp.console_errors:
            cdp.console_errors.extend(f'[shadow.html] {err}' for err in shadow_cdp.console_errors)
        if shadow_cdp.page_errors:
            cdp.page_errors.extend(f'[shadow.html] {err}' for err in shadow_cdp.page_errors)

        if failures:
            details = '; '.join(f'{label}: {type(exc).__name__}: {exc}' for label, exc in failures)
            raise AssertionError(f'Picker interaction checks failed ({details})') from failures[0][1]

    print('Picker keyboard and wheel regressions passed (document + ShadowRoot).')


class _QuietFixtureHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


def _terminate_process(proc: subprocess.Popen[bytes], timeout: float = 5.0) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        finally:
            proc.wait(timeout=timeout)
    except ProcessLookupError:
        pass


def run_standalone(repo_root: Path = REPO_ROOT) -> None:
    """Launch headless Chromium, serve the bundled picker fixture, and run all checks."""
    chrome_bin = find_chromium_binary()
    with ExitStack() as stack:
        root = Path(stack.enter_context(
            tempfile.TemporaryDirectory(prefix='picker-interactions-', ignore_cleanup_errors=True)
        ))
        fixtures = root / 'ui-fixtures'
        fixtures.mkdir()
        fixture_srv = ThreadingHTTPServer(
            ('127.0.0.1', 0),
            partial(_QuietFixtureHandler, directory=str(fixtures)),
        )
        stack.callback(fixture_srv.server_close)
        server_thread = threading.Thread(target=fixture_srv.serve_forever, daemon=True)
        server_thread.start()
        stack.callback(server_thread.join, 5.0)
        stack.callback(fixture_srv.shutdown)
        fixture_origin = f'http://127.0.0.1:{fixture_srv.server_port}'

        cdp = _launch_chromium(chrome_bin, root, stack)
        check_picker_interactions(cdp, repo_root, fixtures / 'picker', f'{fixture_origin}/picker')
        if cdp.console_errors or cdp.page_errors:
            raise AssertionError(
                f'Picker interactions reported browser errors: '
                f'console={cdp.console_errors!r}, page={cdp.page_errors!r}'
            )


def main() -> int:
    run_standalone()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
