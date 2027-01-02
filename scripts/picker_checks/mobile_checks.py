"""Mobile viewport picker, modal focus trap, and fullscreen regression checks."""
from __future__ import annotations

import json

from scripts.picker_checks.page import _PickerPage


def _check_mobile_nvr_picker_and_folder_browser(page: _PickerPage) -> None:
    cdp, filename = page.cdp, page.filename
    js, wait, select, focus, check_focus, ax_name, press = (
        page.js, page.wait, page.select, page.focus, page.check_focus, page.ax_name, page.press,
    )
    page.navigate()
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


def _check_mobile_modal_focus_traps(page: _PickerPage) -> None:
    js, wait, select, focus, check_focus, press = (
        page.js, page.wait, page.select, page.focus, page.check_focus, page.press,
    )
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


def _check_mobile_nvr_fullscreen_and_wheel(page: _PickerPage) -> None:
    js, wait, select, focus, check_focus, press = (
        page.js, page.wait, page.select, page.focus, page.check_focus, page.press,
    )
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
