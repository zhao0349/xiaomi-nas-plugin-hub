"""Synthetic component keyboard and scroll regression checks for the UI smoke gate."""
from pathlib import Path
import json
import subprocess
import time

from scripts.chromium_cdp import CDPClient

FIXTURE = """
import React, { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { NvrRecordingModePicker } from './frontend/src/workbenches/nvr/NvrRecordingMode';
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
import { setInlineWorkbenchRuntimeContext } from './frontend/src/lib/workbenchClient';
import { DiagnosticsModal } from './frontend/src/components/DiagnosticsModal';
import { newDiagnosticsQuery } from './frontend/src/lib/diagnosticsClient';
import css from './frontend/src/index.css';
const root = location.pathname.endsWith('shadow.html') ? document.body.attachShadow({mode:'open'}) : document.body;
root.appendChild(document.createElement('style')).textContent = css;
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
function App() {
  const [modal, setModal] = useState('');
  return <>
    <ModalFocusFixture/>
    <button id="open-folder" onClick={()=>setModal('folder')}>Folder</button>
    <button id="open-stack" onClick={()=>setModal('stack')}>Stack</button>
    <button id="updateCenterBtn" onClick={()=>setModal('updates')}>Updates</button>
    {modal==='updates' && <UpdateFixture onClose={()=>setModal('')}/>}
    <button id="open-backup" onClick={()=>{setInlineWorkbenchRuntimeContext('micloudbackup',
      {basePath:'/fixture',marketPath:'/'});setModal('backup')}}>Backup</button>
    {modal==='backup' && <MiCloudBackupWorkbench/>}
    <button id="open-songloft" onClick={()=>{setInlineWorkbenchRuntimeContext('songloft',
      {basePath:'/fixture',marketPath:'/'});setModal('songloft')}}>Songloft</button>
    {modal==='songloft' && <SongloftWorkbench/>}
    <NvrRecordingModePicker ctx={{basePath:'/fixture'}} camera={{id:'demo',recordingMode:'motion',motionSensitivity:'medium'}}
      disabled={false} onUpdated={()=>{}}/>
    <Wheel allDisabled={false}/><Wheel allDisabled={true}/>
    <DesktopCases/>
    {modal==='folder' && <FolderBrowserModal modalId="folder" title="Folder" storageLabel="Test"
      directories={['/demo/Photos','/demo/Photos/Child']} initialPath="/demo" rootPath="/demo"
      triggerElementId="open-folder" onCancel={()=>setModal('')} onConfirm={()=>setModal('')}/>}
    <ModalStackHost stack={modal==='stack' ? [{id:'stack',title:'Stack',triggerElementId:'open-stack'}]:[]}
      lastRestoredTriggerId={null} onPopTop={()=>setModal('')}
      renderBody={()=> <><button id="before-anchor">Before</button><div tabIndex={-1} id="anchor">
        <button id="after-anchor">After</button></div>
        <details><summary id="paths">Paths</summary><button id="per-path">Override</button></details></>}
      renderFooter={()=> <button id="footer">Done</button>}/>
  </>;
}
createRoot(root.appendChild(document.createElement('main'))).render(<App/>);
"""


def check_picker_interactions(cdp: CDPClient, repo_root: Path, fixture_dir: Path) -> None:
    """Exercise production components in a standalone DOM and managed-plugin ShadowRoot."""
    fixture_dir.mkdir()
    for filename in ('document.html', 'shadow.html'):
        (fixture_dir / filename).write_text(
            '<meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<body><script src="fixture.js"></script>', encoding='utf-8')

    with (fixture_dir / 'fixture.js').open('wb') as bundle:
        subprocess.run(['node', '-e', "require('esbuild').buildSync({stdin:{contents:"
                        "require('fs').readFileSync(0,'utf8'),loader:'tsx',resolveDir:process.cwd()},"
                        "bundle:true,loader:{'.css':'text','.svg':'dataurl'},jsx:'automatic',define:"
                        "{'process.env.NODE_ENV':'\\\"production\\\"'}})"],
                       cwd=repo_root, input=FIXTURE.encode(), stdout=bundle, check=True)

    cdp.call('Emulation.setDeviceMetricsOverride', {
        'width': 390, 'height': 844, 'deviceScaleFactor': 1, 'mobile': True,
    })
    cdp.call('Emulation.setTouchEmulationEnabled', {'enabled': True, 'maxTouchPoints': 5})

    # Keep all selector access root-scoped; focus inside a ShadowRoot is not document.activeElement.
    def js(expr):
        return cdp.eval_js(f"(() => {{const r=document.body?.shadowRoot || document;"
                           f"const q=s=>r.querySelector(s);return ({expr});}})()")

    def wait(expr):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if js(expr):
                return
            time.sleep(0.05)
        raise AssertionError(f'Picker interaction failed: {expr}')

    def select(selector):
        return f'q({json.dumps(selector)})'

    def focus(selector):
        js(f'{select(selector)}.focus()')
        wait(f'!!{select(selector)} && r.activeElement === {select(selector)}')

    def check_focus(selector):
        wait(f'!!{select(selector)} && r.activeElement === {select(selector)}')

    def press(key, shift=False):
        code = {'Tab': 9, 'ArrowRight': 39, 'ArrowDown': 40, 'Escape': 27, 'Enter': 13, 'End': 35, ' ': 32}[key]
        for kind in ('keyDown', 'keyUp'):
            event = {'type': kind, 'key': key, 'code': 'Space' if key == ' ' else key, 'windowsVirtualKeyCode': code,
                     'modifiers': 8 if shift else 0}
            if key == 'Enter' and kind == 'keyDown':
                event['text'] = '\r'
            cdp.call('Input.dispatchKeyEvent', event)

    for filename in ('document.html', 'shadow.html'):
        cdp.call('Page.navigate', {'url': (fixture_dir / filename).as_uri()})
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
    for filename in ('document.html', 'shadow.html'):
        cdp.call('Page.navigate', {'url': (fixture_dir / filename).as_uri()})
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

        # Delayed service responses exercise the actual controls while they are busy.
        js("""(window.rebuildStarts=0, window.fetch=async (path,init)=>{
          const respond=data=>Response.json({ok:true,...data});
          if (path.includes('recording-mode') || path.endsWith('runs/settings'))
            return new Promise(done=>{window.answer=data=>done(respond(data));});
          if(path.endsWith('/local/state')) return respond({running:true,libraryPath:''});
          if(path.endsWith('/library/sources')) return respond({sources:[],includeVideo:false});
          if(path.endsWith('/library/scan/progress')) return respond({status:'idle'});
          if(path.endsWith('/cloud/settings')) return respond({serverUrl:'',suggestedUrls:[]});
          if(path.endsWith('/accounts')) {
            window.slAccountsFetches = (window.slAccountsFetches || 0) + 1;
            return respond({accounts:window.slAccounts || []});
          }
          if(path.endsWith('/auth/qrcode')) {
            const qr=respond({accountId:'sample',loginUrl:'https://account.xiaomi.com/'});
            return window.delayQr ? new Promise(done=>{window.finishQr=()=>done(qr)}) : qr;
          }
          if(path.endsWith('/auth/poll')) {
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
          if(path.endsWith('/state')) return respond({accounts:[{accountId:'a',nickname:'Test'}],tasks:[],recentRuns:[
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
        focus('#open-songloft')
        press('Enter')
        cloud_toggle = 'button[aria-controls=sl-cloud-options]'
        wait(f'{select(cloud_toggle)}?.getAttribute("aria-expanded") === "false"')
        js(f'{select(cloud_toggle)}.click()')
        wait("!!q('#sl-bind-account-btn')")
        js("q('#sl-bind-account-btn').click()")
        check_focus('[data-testid=sl-login-dialog] .hg-modal-close-btn')
        wait("!!q('[data-testid=sl-copy-auth-link]') && q('[data-testid=sl-login-dialog] [role=tablist]')?.querySelectorAll('[role=tab]').length === 3")
        wait("q('[data-testid=sl-login-error]')?.textContent.includes('二维码已过期')")
        press('Escape')
        wait("!q('[data-testid=sl-login-dialog]')")
        check_focus('#sl-bind-account-btn')
        wait("!q('.sl-form [role=alert]')")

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
        js("[...q('[data-testid=sl-login-dialog]').querySelectorAll('[role=tab]')][1].click()")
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
        js("[...q('[data-testid=sl-login-dialog]').querySelectorAll('[role=tab]')][2].click()")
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
            js("[...q('[data-testid=sl-login-dialog]').querySelectorAll('[role=tab]')][2].click()")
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
        js('q("[aria-label=小米云备份视图]").querySelectorAll("button")[2].click()')
        limit = '[data-testid=mcb-runs-limit-picker-trigger]'
        wait(f'!!{select(limit)}')
        # file: fixtures model the desktop app, where an anchor click is not a download receipt.
        report = '[data-testid=mcb-rebuild-report-report]'
        wait(f'{select(report)}?.textContent === "查看清单"')
        js("""(Object.defineProperty(navigator,'clipboard',{configurable:true,value:{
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
        js("window.reportBody=('/demo/仅本地.txt\\n').repeat(20000)")
        js(f'{select(report)}.click()')
        wait(f'{select(area)}?.value.endsWith("\\n") && window.reportBody.startsWith({select(area)}.value) && '
             f'{select(area)}.value.length < window.reportBody.length && !!q("[role=dialog]")')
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
        js('q("[aria-label=小米云备份视图]").querySelector("button").click()')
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

        # 1. Shared useModalKeyboardFocus fallback recovery (disable, unmount, all-disabled + Tab, nested safety)
        js('q("#open-recovery-modal").click()')
        wait('!!q("[data-testid=recovery-dialog]")')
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
    print('Picker keyboard and wheel regressions passed (document + ShadowRoot).')
