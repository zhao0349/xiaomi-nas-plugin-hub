"""Environments 1 & 2: PC and mobile Xiaomi NAS App host walkthroughs."""

from __future__ import annotations

import json
from typing import Any

from hub.registry import atomic_write_json
from scripts.ui_smoke.checks import _WalkthroughSession


def _run_env1_pc_xiaomi_app(session: _WalkthroughSession) -> dict[str, Any]:
    cdp = session.cdp
    session.nav(f"{session.fixture_origin}/tests/webapp_shell_copy.html", "[data-copy-result]")
    copy_result = cdp.eval_js("document.documentElement.dataset.copyResult")
    if copy_result != "passed":
        raise AssertionError(f"Web app desktop copy fallback: {copy_result}")

    # ENV 1: PC Xiaomi App (/C:/plugin/... + 20px host font + Shadow DOM)
    session.set_env(1280, 800, 1.25, False, "light")
    session.nav(f"http://127.0.0.1:{session.gw_port}/C:/plugin/10001/pluginhub/index.html", "#pluginGrid")
    session.wait_for_market_icons()
    cdp.eval_js("document.documentElement.style.fontSize = '20px';")
    session.set_theme("light")
    desktop_micro_app_scroll_ok = bool(cdp.eval_js("(()=>{const sh=document.querySelector('.hg-app-shell[data-host-channel=\"desktop_micro_app\"]');const sc=sh?.querySelector(':scope > .hg-desktop-scrollport[data-hg-scroll-container=\"true\"]');if(!sh||!sc)return false;const scs=getComputedStyle(sh);const ov=getComputedStyle(sc).overflowY;return scs.contain.includes('layout') && scs.contain.includes('paint') && scs.overflowY==='hidden' && (ov==='auto'||ov==='scroll') && sc.clientHeight <= window.innerHeight + 2;})()"))

    # Verify official app monitor normal state (+2 flat pill, alert non-gradient uniform fill, and 3-bar 36x36 Hub menu icon)
    official_normal_ok = bool(cdp.eval_js("(()=>{const btn=document.querySelector('[data-testid=\"official-apps-normal-trigger\"]');const cnt=btn?.querySelector('[data-testid=\"official-apps-normal-count\"]');if(!btn||(cnt?.textContent||'').trim()!=='+2')return false;const s=getComputedStyle(btn);if(s.backgroundImage!=='none'||s.boxShadow!=='none'||s.borderTopWidth!=='0px')return false;if((document.body.innerText||'').includes('未装官方插件'))return false;btn.click();return true;})()"))
    session.wait_u("Boolean(document.querySelector('[data-testid=\"official-apps-normal-popover\"]'))", 5.0)
    official_popover_ok = bool(official_normal_ok and cdp.eval_js("(()=>{const pop=document.querySelector('[data-testid=\"official-apps-normal-popover\"]');if(!pop)return false;const txt=pop.textContent||'';return txt.includes('正常运行中的官方应用（1）') && txt.includes('正常运行中的其他应用（1）') && txt.includes('迅雷下载') && txt.includes('百度网盘');})()"))
    session.esc()
    official_popover_closed = bool(official_popover_ok and session.wait_u("Boolean(!document.querySelector('[data-testid=\"official-apps-normal-popover\"]'))", 5.0))
    hub_menu_btn_geometry_ok = bool(cdp.eval_js("(()=>{const btn=document.getElementById('hubMoreMenuBtn');const svg=btn?.querySelector('svg');if(!btn||!svg)return false;const br=btn.getBoundingClientRect(),sr=svg.getBoundingClientRect();return br.width>=34 && br.height>=34 && sr.width>=16 && sr.height>=16 && svg.querySelectorAll('line').length===3;})()"))

    # Verify Hub category segmented sliding thumb moves across full range without overflow, then restore 'all'
    hub_slider_before = cdp.eval_js("(()=>{const seg=document.querySelector('.hg-toolbar-row .hg-segmented');const th=seg?.querySelector('.hg-sliding-thumb');const radios=[...(seg?.querySelectorAll('[role=\"radio\"]')||[])];if(!seg||seg.getAttribute('role')!=='radiogroup'||!th||radios.length<2)return null;const t0=th.getBoundingClientRect().left;window.__hgSliderMaxOverflow=0;window.__hgSliderTracking=true;const probe=()=>{if(!window.__hgSliderTracking)return;window.__hgSliderMaxOverflow=Math.max(window.__hgSliderMaxOverflow,seg.scrollWidth-seg.clientWidth);requestAnimationFrame(probe);};requestAnimationFrame(probe);radios[radios.length-1].click();return {w:th.getBoundingClientRect().width,t0};})()")
    if isinstance(hub_slider_before, dict):
        t0_val = float(hub_slider_before.get("t0", 0))
        session.wait_u(f"Boolean((() => {{ const th = document.querySelector('.hg-toolbar-row .hg-segmented .hg-sliding-thumb'); return th && th.getBoundingClientRect().left > {t0_val!r} + 20; }})())", 5.0)
        session.wait_animations(".hg-toolbar-row .hg-segmented .hg-sliding-thumb", timeout=1.0)
    hub_slider_moved = cdp.eval_js("(()=>{const seg=document.querySelector('.hg-toolbar-row .hg-segmented');const th=seg?.querySelector('.hg-sliding-thumb');const radios=[...(seg?.querySelectorAll('[role=\"radio\"]')||[])];if(!seg||!th||!radios.length)return null;const t1=th.getBoundingClientRect().left;radios[0].click();return t1;})()")
    if isinstance(hub_slider_before, dict):
        t0_val = float(hub_slider_before.get("t0", 0))
        session.wait_u(f"Boolean((() => {{ const th = document.querySelector('.hg-toolbar-row .hg-segmented .hg-sliding-thumb'); return th && Math.abs(th.getBoundingClientRect().left - {t0_val!r}) <= 2; }})())", 5.0)
        session.wait_animations(".hg-toolbar-row .hg-segmented .hg-sliding-thumb", timeout=1.0)
    hub_slider_max_overflow = cdp.eval_js("(()=>{window.__hgSliderTracking=false;return Number(window.__hgSliderMaxOverflow ?? 999);})()")
    hub_slider_ok = bool(isinstance(hub_slider_before, dict) and float(hub_slider_before.get("w", 0)) > 20 and isinstance(hub_slider_moved, (int, float)) and float(hub_slider_moved) > float(hub_slider_before.get("t0", 0)) + 20)
    slider_no_overflow_ok = bool(hub_slider_ok and isinstance(hub_slider_max_overflow, (int, float)) and float(hub_slider_max_overflow) <= 1.0)

    # Mutate official registry so baidunetdisk is stopped -> alert banner + deeper crimson pill, then restore
    reg_raw = json.loads(session.installer.registry.registry_path.read_text(encoding="utf-8"))
    reg_raw["baidunetdisk"]["status"] = "stopped"
    atomic_write_json(session.installer.registry.registry_path, reg_raw)
    cdp.eval_js("document.getElementById('refreshBtn')?.click()")
    alert_seen = session.wait_u("Boolean(document.querySelector('.hg-coexistence-bar.is-alert [data-testid=\"official-app-abnormal-baidunetdisk\"]'))", 5.0)
    official_alert_ok = bool(alert_seen and cdp.eval_js("(()=>{const bar=document.querySelector('.hg-coexistence-bar.is-alert');const ab=document.querySelector('[data-testid=\"official-app-abnormal-baidunetdisk\"]');const norm=document.querySelector('[data-testid=\"official-apps-normal-trigger\"] [data-testid=\"official-apps-normal-count\"]');if(!bar||!ab||!norm)return false;const bs=getComputedStyle(bar),abs=getComputedStyle(ab);return bs.backgroundImage==='none' && abs.backgroundImage==='none' && (ab.textContent||'').includes('异常：百度网盘') && (norm.textContent||'').trim()==='+1';})()"))
    session.snap("01a_pc_app_hub_official_alert_light", "pc_xiaomi_app")
    reg_raw["baidunetdisk"]["status"] = "running"
    atomic_write_json(session.installer.registry.registry_path, reg_raw)
    cdp.eval_js("document.getElementById('refreshBtn')?.click()")
    session.wait_u("Boolean(!document.querySelector('.hg-coexistence-bar.is-alert') && document.querySelector('[data-testid=\"official-apps-normal-trigger\"] [data-testid=\"official-apps-normal-count\"]')?.textContent?.trim()==='+2')", 5.0)
    official_monitor_ok = bool(official_popover_closed and official_alert_ok)

    cdp.eval_js("document.querySelector('.hg-search-input')?.focus()")
    cdp.call("Input.insertText", {"text": "Docker"})
    session.wait_u("document.querySelector('.hg-search-input')?.value === 'Docker' && Boolean(document.querySelector('.hg-search-clear'))", 5.0)
    session.snap("01_pc_app_hub_light", "pc_xiaomi_app", full=True)
    cdp.eval_js("document.querySelector('.hg-search-clear')?.click()")
    session.set_theme("dark")
    session.check_menu_keys("hubMoreMenuBtn", lambda: session.set_env(844, 390, 1.25, False, "dark"))
    session.set_env(1280, 800, 1.25, False, "dark")
    cdp.eval_js("document.getElementById('hubMoreMenuBtn')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"hg-hub-more-menu\"]'))", 5.0)
    hub_menu_theme_ok = bool(cdp.eval_js("(()=>{const m=document.querySelector('[data-testid=\"hg-hub-more-menu\"]');if(!m)return false;const btns=[...m.querySelectorAll('.hg-theme-switch button')];const th=m.querySelector('.hg-theme-switch .hg-sliding-thumb');return btns.length===3 && btns.every((b)=>Boolean(b.querySelector('svg')) && (b.textContent||'').trim()==='') && Boolean(th && th.getBoundingClientRect().width>=20);})()"))
    cdp.eval_js("document.getElementById('diagnosticsBtn')?.click()")
    diag_open_ok = session.wait_u("Boolean(document.querySelector('[data-testid=\"hg-diagnostics-preview\"]'))", 5.0)
    # V3 diagnostics replaced the include-logs checkbox with a scoped AdaptivePicker.
    # Exercise the new path rather than simply checking that the dialog opens.
    diag_overview_ok = bool(diag_open_ok and cdp.eval_js("""(()=>{
        const modal=document.querySelector('[data-testid="hg-diagnostics-modal"]');
        const dlg=modal?.closest('[role="dialog"]');
        const picker=modal?.querySelector('button.hg-picker-trigger[aria-label="导出范围"]');
        const rect=picker?.getBoundingClientRect();
        const download=dlg?.querySelector('[data-testid="hg-diagnostics-download-btn"]');
        const copy=[...(dlg?.querySelectorAll('button')||[])].find(b=>b.textContent?.trim()==='复制当前页 JSON');
        if(!picker || picker.disabled || !rect || rect.width<34 || rect.height<34
            || !picker.textContent?.includes('系统概况（不含日志）') || !download || download.disabled
            || download.textContent?.trim()!=='下载诊断 ZIP' || !copy || copy.disabled) return false;
        const report=JSON.parse(modal.querySelector('[data-testid="hg-diagnostics-preview"]').textContent);
        return report.schemaVersion===3 && report.scope.kind==='overview' && report.scope.pluginIds.length===0
            && report.logs.enabled===false && report.logs.entries.length===0;
    })()"""))
    cdp.eval_js("""document.querySelector('[data-testid="hg-diagnostics-modal"] button.hg-picker-trigger[aria-label="导出范围"]')?.click()""")
    session.wait_u("""Boolean(document.querySelector('[role="listbox"][aria-label="选择导出范围"] [role="option"]'))""", 5.0)
    diag_scope_picker_ok = bool(cdp.eval_js("""(()=>{
        const choices=[...document.querySelectorAll('[role="listbox"][aria-label="选择导出范围"] [role="option"]')];
        const labels=choices.map(b=>b.querySelector('.hg-picker-option-primary')?.textContent?.trim());
        const i=labels.indexOf('指定插件（含日志）');
        if(i<0 || labels.length!==3 || !labels.includes('系统概况（不含日志）')
            || !labels.includes('全部（含日志）')) return false;
        choices[i].click(); return true;
    })()"""))
    session.wait_u("""Boolean(document.getElementById('diag-scope-pcbackup') && document.getElementById('diag-scope-dockerctl'))""", 5.0)
    diag_empty_scope_ok = bool(cdp.eval_js("""(()=>{
        const inputs=['dockerctl','pcbackup'].map(id=>document.getElementById('diag-scope-'+id));
        const download=document.querySelector('[data-testid="hg-diagnostics-download-btn"]');
        return Boolean(download?.disabled) && !document.querySelector('[data-testid="hg-diagnostics-preview"]')
            && inputs.every(inp=>{
                const box=inp?.parentElement?.querySelector('.hg-check-box'), rect=box?.getBoundingClientRect();
                return inp && !inp.disabled && !inp.checked && rect && rect.width>=16 && rect.height>=16;
            });
    })()"""))
    # Each checkbox must remain selectable before generating; multi-selection must not trigger intermediate captures.
    for pid in ("dockerctl", "pcbackup"):
        cdp.eval_js(f"document.getElementById('diag-scope-{pid}')?.click()")
        session.wait_u(f"Boolean(document.getElementById('diag-scope-{pid}')?.checked)", 5.0)
    diag_generate_ok = bool(cdp.eval_js("""(()=>{
        const modal=document.querySelector('[data-testid="hg-diagnostics-modal"]');
        const download=document.querySelector('[data-testid="hg-diagnostics-download-btn"]');
        const generate=[...(modal?.querySelectorAll('button')||[])].find(b=>b.textContent?.trim()==='生成预览');
        if(!download?.disabled || modal?.querySelector('[data-testid="hg-diagnostics-preview"]')
            || !generate || generate.disabled) return false;
        generate.click(); return true;
    })()"""))
    diag_scoped_open_ok = session.wait_u("""Boolean(document.querySelector('[data-testid="hg-diagnostics-preview"]'))""", 5.0)
    diag_scoped_ok = bool(diag_scoped_open_ok and cdp.eval_js("""(()=>{
        const modal=document.querySelector('[data-testid="hg-diagnostics-modal"]');
        const dlg=modal?.closest('[role="dialog"]');
        const download=dlg?.querySelector('[data-testid="hg-diagnostics-download-btn"]');
        const copy=[...(dlg?.querySelectorAll('button')||[])].find(b=>b.textContent?.trim()==='复制当前页 JSON');
        const report=JSON.parse(modal.querySelector('[data-testid="hg-diagnostics-preview"]').textContent);
        const expected='dockerctl,pcbackup';
        return report.schemaVersion===3 && report.scope.kind==='plugins' && report.logs.enabled===true
            && report.options.windowMinutes===60 && [...report.scope.pluginIds].sort().join(',')===expected
            && report.plugins.packages.map(p=>p.id).sort().join(',')===expected
            && report.logs.sources.map(source=>source.id).sort().join(',')===expected
            && !('host' in report) && !('preflight' in report)
            && download && !download.disabled && download.textContent?.trim()==='下载诊断 ZIP'
            && copy && !copy.disabled;
    })()"""))
    session.esc()
    diag_closed_ok = session.wait_u("""Boolean(!document.querySelector('[data-testid="hg-diagnostics-modal"]'))""", 5.0)
    hub_more_menu_ok = bool(hub_menu_btn_geometry_ok and hub_menu_theme_ok and diag_overview_ok
                            and diag_scope_picker_ok and diag_empty_scope_ok and diag_generate_ok
                            and diag_scoped_ok and diag_closed_ok)

    # Verify modal backdrop blur stays strictly bounded inside a smaller, offset desktop child window even after scrolling.
    cdp.eval_js("""(()=>{
        const mv = document.getElementById('marketView');
        const sc = document.querySelector('.hg-app-shell[data-host-channel="desktop_micro_app"] > .hg-desktop-scrollport');
        if (mv) {
            mv.style.margin = '48px 0 0 72px';
            mv.style.width = '780px';
            mv.style.height = '420px';
            mv.style.overflow = 'hidden';
        }
        if (sc) sc.scrollTop = 180;
    })()""")
    session.wait_u("""(()=>{
        const sh = document.querySelector('.hg-app-shell[data-host-channel="desktop_micro_app"]');
        if (!sh) return false;
        const r = sh.getBoundingClientRect();
        return Math.abs(r.left - 72) <= 2 && Math.abs(r.top - 48) <= 2
            && Math.abs(r.width - 780) <= 2 && Math.abs(r.height - 420) <= 2;
    })()""", 5.0)
    session.choose_menu_item("hubMoreMenuBtn", "diagnosticsBtn")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"hg-diagnostics-preview\"]') && document.querySelector('.hg-modal-backdrop'))", 5.0)
    desktop_blur_contained_ok = bool(cdp.eval_js("""(()=>{
        const sh = document.querySelector('.hg-app-shell[data-host-channel="desktop_micro_app"]');
        const sc = sh?.querySelector(':scope > .hg-desktop-scrollport');
        const bd = document.querySelector('.hg-modal-backdrop');
        const dlg = bd?.querySelector('.hg-modal-dialog');
        if (!sh || !sc || !bd || !dlg) return false;
        const cs = getComputedStyle(bd);
        const bf = cs.backdropFilter || cs.webkitBackdropFilter || '';
        const sr = sh.getBoundingClientRect(), br = bd.getBoundingClientRect(), dr = dlg.getBoundingClientRect();
        const boundsMatch = Math.abs(br.left - sr.left) <= 2 && Math.abs(br.top - sr.top) <= 2
            && Math.abs(br.right - sr.right) <= 2 && Math.abs(br.bottom - sr.bottom) <= 2;
        const dialogInside = dr.left >= sr.left - 2 && dr.top >= sr.top - 2
            && dr.right <= sr.right + 2 && dr.bottom <= sr.bottom + 2;
        return bf.includes('blur(') && boundsMatch && dialogInside && sc.style.overflowY === 'hidden';
    })()"""))
    session.esc()
    session.wait_u("Boolean(!document.querySelector('[data-testid=\"hg-diagnostics-modal\"]'))", 5.0)
    cdp.eval_js("""(()=>{
        const mv = document.getElementById('marketView');
        const sc = document.querySelector('.hg-app-shell[data-host-channel="desktop_micro_app"] > .hg-desktop-scrollport');
        if (mv) {
            mv.style.removeProperty('margin');
            mv.style.removeProperty('width');
            mv.style.removeProperty('height');
            mv.style.removeProperty('overflow');
        }
        if (sc) sc.scrollTop = 0;
    })()""")
    session.wait_u("""(()=>{
        const sh = document.querySelector('.hg-app-shell[data-host-channel="desktop_micro_app"]');
        if (!sh) return false;
        const r = sh.getBoundingClientRect();
        return Math.abs(r.left) <= 2 && Math.abs(r.top) <= 2 && Math.abs(r.height - window.innerHeight) <= 2;
    })()""", 5.0)
    desktop_micro_app_scroll_ok = bool(desktop_micro_app_scroll_ok and desktop_blur_contained_ok)

    def position_card(top: int) -> None:
        cdp.eval_js(f"""(() => {{
            const button = document.getElementById('hg-card-menu-trigger-dockerctl');
            const sc = button.closest('.hg-desktop-scrollport');
            sc.scrollTop += button.getBoundingClientRect().top - {top};
        }})()""")

    position_card(580)
    session.check_menu_keys("hg-card-menu-trigger-dockerctl", lambda: position_card(128))
    session.choose_menu_item("hg-card-menu-trigger-dockerctl", "hg-uninstall-trigger-dockerctl")
    session.wait_u("Boolean(document.querySelector('[role=dialog]'))")
    session.snap("02_pc_app_uninstall_modal_dark", "pc_xiaomi_app")
    session.esc()

    session.dm_b.ups.on_battery = False
    cdp.eval_js("document.querySelector('.hg-plugin-card[data-plugin-id=\"devicemanager\"] .hg-btn-open-main')?.click()")
    session.wait_u("Boolean(document.getElementById('managedPluginView')?.shadowRoot?.querySelector('#drivesList')?.textContent.includes('WDC'))")
    session.wait_for_brand_logo(in_shadow=True)
    session.set_theme("light")
    cdp.eval_js("(()=>{const s=document.getElementById('managedPluginView')?.shadowRoot?.querySelector('.hg-chart-svg');if(s){const r=s.getBoundingClientRect();s.dispatchEvent(new MouseEvent('click',{bubbles:true,clientX:r.right-4,clientY:r.top+r.height/2}));}})()")
    session.wait_u("Boolean(document.getElementById('managedPluginView')?.shadowRoot?.querySelector('.hg-chart-popover'))", 5.0)
    session.snap("03_pc_app_shadow_dm_normal_light", "pc_xiaomi_app", full=True)
    normal_storage_copy_ok = bool(cdp.eval_js("(()=>{const sr=document.getElementById('managedPluginView')?.shadowRoot;const sto=sr?.querySelector('#storageBar')?.closest('.hg-dm-metric-card')?.textContent||'';return sto.includes('存储空间将满') && !sto.includes('负载偏高');})()"))
    popover_shown_ok = bool(cdp.eval_js("(()=>{const sr=document.getElementById('managedPluginView')?.shadowRoot;const pop=sr?.querySelector('.hg-chart-popover');const well=sr?.querySelector('.hg-chart-recessed-well');if(!sr||!pop||!well||sr.querySelector('.hg-chart-unpin-btn')||sr.querySelector('.hg-theme-switch'))return false;const pr=pop.getBoundingClientRect(),wr=well.getBoundingClientRect();return pr.width>20&&pr.height>20&&pr.left>=wr.left-2&&pr.right<=wr.right+2;})()"))
    cdp.eval_js("(()=>{const sr=document.getElementById('managedPluginView')?.shadowRoot;const out=sr?.querySelector('.hg-dm-panel-title');if(out){out.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true,composed:true}));out.dispatchEvent(new MouseEvent('click',{bubbles:true}));}})()")
    popover_dismissed_ok = bool(session.wait_u("Boolean(!document.getElementById('managedPluginView')?.shadowRoot?.querySelector('.hg-chart-popover'))", 5.0))
    chart_popover_ok = bool(popover_shown_ok and popover_dismissed_ok)

    session.dm_b.ups.on_battery = True
    cdp.eval_js("document.getElementById('managedPluginView')?.shadowRoot?.getElementById('refreshBtn')?.click()")
    session.wait_u("Boolean(document.getElementById('managedPluginView')?.shadowRoot?.querySelector('.hg-ups-countdown-box'))", 5.0)
    session.set_theme("dark")
    session.snap("04_pc_app_shadow_dm_ups_emergency_dark", "pc_xiaomi_app", full=True)
    session.dm_b.ups.on_battery = False
    session.dm_b.high_pressure = True
    session.set_theme("light")
    cdp.eval_js("document.getElementById('managedPluginView')?.shadowRoot?.getElementById('refreshBtn')?.click()")
    session.wait_u("Boolean((document.getElementById('managedPluginView')?.shadowRoot?.getElementById('cpuValue')?.textContent||'').includes('93.4%'))", 5.0)
    session.snap("04a_pc_app_shadow_dm_high_usage_light", "pc_xiaomi_app", full=True)
    high_pressure_copy_ok = bool(cdp.eval_js("(()=>{const sr=document.getElementById('managedPluginView')?.shadowRoot;if(!sr)return false;const cpu=sr.querySelector('#cpuBar')?.closest('.hg-dm-metric-card')?.textContent||'';const mem=sr.querySelector('#memBar')?.closest('.hg-dm-metric-card')?.textContent||'';const sto=sr.querySelector('#storageBar')?.closest('.hg-dm-metric-card')?.textContent||'';return cpu.includes('高负载告警') && mem.includes('内存占用偏高') && sto.includes('存储空间告急') && !sto.includes('高负载告警');})()"))
    session.dm_b.high_pressure = False
    session.dm_b.ups.on_battery = True
    cdp.eval_js("document.getElementById('managedPluginView')?.shadowRoot?.getElementById('returnToMarket')?.click()")
    session.wait_u("Boolean(document.getElementById('managedPluginView')?.hidden && !document.getElementById('marketView')?.hidden)", 5.0)

    session.set_theme("light")
    cdp.eval_js("document.querySelector('.hg-plugin-card[data-plugin-id=\"dockerctl\"] .hg-btn-open-main')?.click()")
    inline_ok = session.wait_u("Boolean(!document.getElementById('managedPluginView')?.shadowRoot?.querySelector('iframe.managed-plugin-frame') && document.getElementById('managedPluginView')?.shadowRoot?.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-trigger\"]'))")
    session.wait_for_brand_logo(in_shadow=True)
    single_topbar = bool(inline_ok and cdp.eval_js("Boolean(document.getElementById('managedPluginView')?.shadowRoot && !document.getElementById('managedPluginView').shadowRoot.querySelector('.managed-plugin-bar') && document.getElementById('managedPluginView').shadowRoot.querySelector('[data-return-to-market]'))"))
    session.snap("05_pc_app_inline_dockerctl_light", "pc_xiaomi_app")
    cdp.eval_js("document.getElementById('managedPluginView')?.shadowRoot?.querySelector('[data-return-to-market]')?.click()")
    return_closed = session.wait_u("Boolean(document.getElementById('managedPluginView')?.hidden && !document.getElementById('marketView')?.hidden)", 6.0)

    cdp.eval_js("document.querySelector('.hg-plugin-card[data-plugin-id=\"nvr\"] .hg-btn-open-main')?.click()")
    nvr_shadow_ok = session.wait_u("Boolean(!document.getElementById('managedPluginView')?.shadowRoot?.querySelector('iframe.managed-plugin-frame') && document.getElementById('managedPluginView')?.shadowRoot?.querySelector('[data-testid=\"nvr-workbench\"]'))", 6.0)
    # A floating desktop child window resizes without resizing the Chromium viewport.
    host = "document.getElementById('managedPluginView')"
    for height in (290, 460):
        cdp.eval_js(f"{host}.style.height = '{height}px'; {host}.style.overflow = 'hidden'")
        fits_host = session.wait_u(f"""(() => {{
            const host = {host}, sc = host.shadowRoot.querySelector('[data-hg-scroll-container]');
            if (!sc || Math.abs(sc.clientHeight - host.clientHeight) > 1) return false;
            sc.scrollTop = sc.scrollHeight;
            return sc.querySelector('main').getBoundingClientRect().bottom <= host.getBoundingClientRect().bottom + 1;
        }})()""", 3.0)
        desktop_micro_app_scroll_ok = desktop_micro_app_scroll_ok and fits_host
    cdp.eval_js(f"{host}.style.removeProperty('height'); {host}.style.removeProperty('overflow')")
    session.snap("05a_pc_app_inline_nvr_light", "pc_xiaomi_app")
    cdp.eval_js("document.getElementById('managedPluginView')?.shadowRoot?.querySelector('[data-return-to-market]')?.click()")
    return_closed = bool(return_closed and session.wait_u("Boolean(document.getElementById('managedPluginView')?.hidden && !document.getElementById('marketView')?.hidden)", 6.0))

    return {
        "desktopMicroAppScrollVerified": desktop_micro_app_scroll_ok,
        "officialMonitorVerified": official_monitor_ok,
        "hubMoreMenuVerified": hub_more_menu_ok,
        "chartPopoverVerified": chart_popover_ok,
        "semanticCapacityCopyVerified": bool(normal_storage_copy_ok and high_pressure_copy_ok),
        "iframeSingleTopbarVerified": single_topbar,
        "iframeWorkbenchReturnClosed": bool(return_closed),
        "sliderNoOverflowVerified": slider_no_overflow_ok,
        "_hub_slider_ok": hub_slider_ok,
        "_nvr_shadow_ok": nvr_shadow_ok,
    }


def _run_env2_mobile_xiaomi_app(session: _WalkthroughSession) -> None:
    # ENV 2: Mobile Xiaomi App WebView
    session.set_env(360, 780, 3.0, True, "light")
    session.nav(f"http://127.0.0.1:{session.gw_port}/plugin/10001/pluginhub/index.html", "#pluginGrid")
    session.set_theme("light")
    session.wait_for_market_icons()
    session.snap("06_mobile_app_360_hub_light", "mobile_xiaomi_app", full=True)

    session.set_env(390, 844, 3.0, True, "dark")
    session.nav(f"http://127.0.0.1:{session.gw_port}/plugin/10001/pluginhub/apps/devicemanager/index.html", "#drivesList")
    session.set_theme("dark")
    session.wait_u("Boolean(document.querySelector('.hg-ups-countdown-box'))", 5.0)
    session.wait_for_brand_logo()
    session.snap("07_mobile_app_390_dm_ups_dark", "mobile_xiaomi_app", full=True)
