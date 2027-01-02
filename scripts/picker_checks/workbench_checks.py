"""MiCloudBackup, modal recovery, account modal, reorder focus, and skiplink checks."""
from __future__ import annotations

import json

from scripts.picker_checks.page import _PickerPage


def _check_micloudbackup_flows(page: _PickerPage) -> None:
    cdp = page.cdp
    js, wait, select, focus, check_focus, click_tab, press = (
        page.js, page.wait, page.select, page.focus, page.check_focus, page.click_tab, page.press,
    )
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
    cdp.call('Emulation.setDeviceMetricsOverride', {'width': 600, 'height': 840, 'deviceScaleFactor': 1, 'mobile': False})
    wait(f'!!q(".mcb-runs-list-view") && r.querySelectorAll({json.dumps(report)}).length === 1 && !!{select(area)}')
    press('Escape')
    check_focus(report)
    cdp.call('Emulation.setDeviceMetricsOverride', {'width': 1000, 'height': 840, 'deviceScaleFactor': 1, 'mobile': False})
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
    cdp.call('Emulation.setDeviceMetricsOverride', {'width': 375, 'height': 812, 'deviceScaleFactor': 1, 'mobile': True})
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
    cdp.call('Emulation.setDeviceMetricsOverride', {'width': 1000, 'height': 840, 'deviceScaleFactor': 1, 'mobile': False})


def _check_modal_recovery_and_account_modals(page: _PickerPage) -> None:
    js, wait, focus, check_focus, press = (
        page.js, page.wait, page.focus, page.check_focus, page.press,
    )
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


def _check_songloft_reorder_focus_and_live_region(page: _PickerPage) -> None:
    filename = page.filename
    js, wait, check_focus = page.js, page.wait, page.check_focus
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


def _check_desktop_skiplink(page: _PickerPage) -> None:
    cdp, filename = page.cdp, page.filename
    js, wait, focus, check_focus, press = (
        page.js, page.wait, page.focus, page.check_focus, page.press,
    )
    cdp.call('Emulation.setDeviceMetricsOverride', {'width': 1280, 'height': 700, 'deviceScaleFactor': 1, 'mobile': False})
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
