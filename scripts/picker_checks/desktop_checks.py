"""Desktop viewport picker, NVR fullscreen bar, and Songloft/NVR busy flow checks."""
from __future__ import annotations

import json

from scripts.picker_checks.page import _PickerPage


def _check_desktop_picker_and_diagnostics(page: _PickerPage) -> None:
    cdp, filename = page.cdp, page.filename
    js, wait, select, focus, check_focus, press = (
        page.js, page.wait, page.select, page.focus, page.check_focus, page.press,
    )
    page.navigate()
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


def _check_desktop_nvr_fullscreen_bar(page: _PickerPage) -> None:
    cdp, filename = page.cdp, page.filename
    js, wait, press = page.js, page.wait, page.press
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


def _check_songloft_and_nvr_busy_flows(page: _PickerPage) -> None:
    js, wait, select, focus, check_focus, click_tab, press = (
        page.js, page.wait, page.select, page.focus, page.check_focus, page.click_tab, page.press,
    )
    trigger = '[data-testid="nvr-mode-demo-trigger"]'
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
