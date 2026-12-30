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
function App() {
  const [modal, setModal] = useState('');
  return <>
    <button id="open-folder" onClick={()=>setModal('folder')}>Folder</button>
    <button id="open-stack" onClick={()=>setModal('stack')}>Stack</button>
    <button id="updateCenterBtn" onClick={()=>setModal('updates')}>Updates</button>
    {modal==='updates' && <UpdateFixture onClose={()=>setModal('')}/>}
    <NvrRecordingModePicker camera={{id:'demo',recordingMode:'motion',motionSensitivity:'medium'}}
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
        wait(f'r.activeElement === {select(selector)}')

    def check_focus(selector):
        wait(f'r.activeElement === {select(selector)}')

    def press(key, shift=False):
        code = {'Tab': 9, 'ArrowRight': 39, 'ArrowDown': 40, 'Escape': 27, 'Enter': 13, 'End': 35}[key]
        for kind in ('keyDown', 'keyUp'):
            event = {'type': kind, 'key': key, 'code': key, 'windowsVirtualKeyCode': code,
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
    print('Picker keyboard and wheel regressions passed (document + ShadowRoot).')
