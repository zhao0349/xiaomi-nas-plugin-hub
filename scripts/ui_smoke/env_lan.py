"""Environments 3 & 4: Desktop LAN browser and mobile Chromium walkthroughs."""

from __future__ import annotations

import json
import sys
from typing import Any

from scripts.ui_smoke.checks import (
    AUDIT_PROBE_JS,
    _WalkthroughSession,
    _brand_logo_error,
    verify_lan_diagnostics_zip,
    verify_update_check_focus,
)
from scripts.ui_smoke.fixtures import _seed_nvr_playback_fixture


def _run_env3_desktop_lan_workbenches(session: _WalkthroughSession, *, hub_slider_ok: bool) -> dict[str, Any]:
    cdp = session.cdp
    # ENV 3: Desktop Chromium LAN Direct + Standalone Workbenches
    session.set_env(1440, 900, 1.0, False, "light")
    session.nav(f"http://127.0.0.1:{session.lan_port}/", ".hg-lan-auth-card")
    session.set_theme("light")
    cdp.eval_js("document.documentElement.classList.add('no-backdrop-blur');")
    session.snap("08_desktop_chromium_lan_login_light", "desktop_chromium")
    cdp.eval_js("document.documentElement.classList.remove('no-backdrop-blur');")
    cdp.eval_js("(()=>{const u=document.getElementById('lan-user-id');if(u){u.focus();u.select();}})()")
    cdp.call("Input.insertText", {"text": "u10001"})
    cdp.eval_js("document.getElementById('lan-password')?.focus()")
    cdp.call("Input.insertText", {"text": session.password})
    cdp.eval_js("document.querySelector('.hg-lan-auth-card form button[type=\"submit\"]')?.click()")
    session.wait_u("Boolean(document.getElementById('pluginGrid'))", 10.0)
    session.wait_for_market_icons()
    session.choose_menu_item("hubMoreMenuBtn", "diagnosticsBtn")
    verify_lan_diagnostics_zip(cdp, f"http://127.0.0.1:{session.lan_port}/", session.root / "diag-downloads", session.wait_u)
    session.esc()
    session.choose_menu_item("hubMoreMenuBtn", "changeLanPasswordBtn")
    session.wait_u("Boolean(document.getElementById('new-lan-password'))", 5.0)
    session.snap("08a_desktop_chromium_lan_reset_light", "desktop_chromium")
    cdp.eval_js("document.querySelector('.hg-lan-auth-card button[type=\"button\"]')?.click()")
    session.wait_u("Boolean(document.getElementById('pluginGrid'))", 5.0)
    topbar_left_before = float(cdp.eval_js("document.querySelector('.hg-topbar-inner')?.getBoundingClientRect().left ?? -1"))
    session.choose_menu_item("hubMoreMenuBtn", "diagnosticsBtn")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"hg-diagnostics-preview\"]'))", 5.0)
    modal_blur_and_jitter_ok = bool(cdp.eval_js(f"(()=>{{const bd=document.querySelector('.hg-modal-backdrop');const tb=document.querySelector('.hg-topbar-inner');if(!bd||!tb)return false;const cs=getComputedStyle(bd);const bf=(cs.backdropFilter||cs.webkitBackdropFilter||'');const leftAfter=tb.getBoundingClientRect().left;return bf.includes('blur(') && Math.abs(leftAfter-({topbar_left_before!r}))<=0.5;}})()"))
    session.esc()
    session.wait_u("Boolean(!document.querySelector('[data-testid=\"hg-diagnostics-modal\"]'))", 5.0)

    verify_update_check_focus(cdp, session.wait_u, session.press)

    # Verify simplified plugin info modal and storage breakdown
    session.choose_menu_item("hg-card-menu-trigger-dockerctl", "hg-plugin-info-trigger-dockerctl")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"hg-storage-toggle-dockerctl\"]'))", 5.0)
    plugin_info_pre_ok = bool(cdp.eval_js("""(()=>{const dlg=document.querySelector('[data-testid="hg-plugin-info-modal-dockerctl"]')?.closest('[role="dialog"]');if(!dlg)return false;const txt=dlg.textContent||'';const sub=dlg.querySelector('.hg-storage-sub')?.textContent?.trim()||'';return txt.includes('未固定') && !txt.includes('可通过「···」菜单固定') && sub==='点击查看明细';})()"""))
    cdp.eval_js("document.querySelector('[data-testid=\"hg-storage-toggle-dockerctl\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('.hg-storage-breakdown'))", 5.0)
    plugin_info_storage_ok = bool(plugin_info_pre_ok and cdp.eval_js("document.querySelectorAll('.hg-storage-path').length === 0"))
    session.esc()
    session.wait_u("Boolean(!document.querySelector('[data-testid=\"hg-plugin-info-modal-dockerctl\"]'))", 5.0)

    # Verify pin icon placement below plugin icon and toast-only feedback (no top dismissible card)
    session.choose_menu_item("hg-card-menu-trigger-dockerctl", "hg-projection-toggle-dockerctl")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"hg-pinned-badge-dockerctl\"]'))", 6.0)
    pinned_ok = bool(cdp.eval_js("""(() => {
        const card = document.querySelector('.hg-plugin-card[data-plugin-id="dockerctl"]');
        const icon = card?.querySelector('.hg-plugin-icon-wrap')?.getBoundingClientRect();
        const pin = card?.querySelector('[data-testid="hg-pinned-badge-dockerctl"]');
        const shield = card?.querySelector('.hg-signature-badge');
        const toast = document.getElementById('toastBanner');
        if (!icon || !pin?.querySelector('svg') || !shield?.querySelector('svg') || !toast) return false;
        const p = pin.getBoundingClientRect(), s = shield.getBoundingClientRect();
        const centered = Math.abs((s.left + p.right) / 2 - (icon.left + icon.right) / 2) <= 1.5;
        const sameRow = Math.abs(p.top - s.top) <= 1.5 && s.right <= p.left;
        const belowIcon = Math.min(p.top, s.top) >= icon.bottom - 1;
        const noTopCard = !document.querySelector('[data-testid="hub-operation-card-dockerctl"], [data-testid="hub-operations-strip"]');
        const toastOk = !toast.hidden && toast.textContent.includes('已固定');
        return centered && sameRow && belowIcon && noTopCard && toastOk && !card.textContent.includes('原生入口已固定');
    })()"""))
    session.snap("08b_desktop_chromium_hub_pinned_light", "desktop_chromium")
    session.choose_menu_item("hg-card-menu-trigger-dockerctl", "hg-projection-toggle-dockerctl")
    session.wait_u("Boolean(!document.querySelector('[data-testid=\"hg-pinned-badge-dockerctl\"]'))", 6.0)
    unpinned_ok = bool(cdp.eval_js("""(() => {
        const shield = document.querySelector('[data-plugin-id="dockerctl"] .hg-signature-badge svg');
        const toast = document.getElementById('toastBanner');
        const noTopCard = !document.querySelector('[data-testid="hub-operation-card-dockerctl"], [data-testid="hub-operations-strip"]');
        return Boolean(shield && toast && !toast.hidden && toast.textContent.includes('已取消') && noTopCard);
    })()"""))
    pinned_indicator_toast_ok = bool(pinned_ok and unpinned_ok)

    session.nav(session.app_url("dockerctl"), "[data-testid='docker-restart-picker-jellyfin-hw-trigger']")
    session.set_theme("light")
    session.wait_for_brand_logo()
    session.snap("09_desktop_chromium_docker_light", "desktop_chromium", full=True)
    # Even with border:none the computed color can remain opaque.
    border_detected = cdp.eval_js("""(() => {
        const picker = document.querySelector('.hg-docker-container-row .hg-picker-trigger:not(:disabled)');
        const saved = picker.style.cssText;
        try {
            picker.style.transition = 'none';
            picker.style.border = 'none';
            return (""" + AUDIT_PROBE_JS + """).innerChecks.restartPickerContrast?.hasSubtleBorder;
        } finally { picker.style.cssText = saved; }
    })()""")
    if border_detected is not False:
        raise AssertionError("Docker restart picker probe did not reject border:none")
    dk_btn_and_slider_ok = bool(cdp.eval_js("(()=>{if(document.querySelector('.hg-theme-switch'))return false;const bs=[...document.querySelectorAll('.hg-btn:not(.hg-btn-ghost)')];const th=document.querySelector('.hg-segmented .hg-sliding-thumb');const tab=document.querySelector('[data-testid=\"docker-tab-compose\"]');if(!bs.length||!th||!tab)return false;const hasOptics=bs.every((el)=>{const s=getComputedStyle(el);return s.backgroundImage.includes('gradient') && s.boxShadow!=='none' && s.backgroundColor!=='rgba(0, 0, 0, 0)';});tab.click();return hasOptics && th.getBoundingClientRect().width>20;})()"))
    session.wait_u("Boolean((() => { const th = document.querySelector('.hg-segmented .hg-sliding-thumb'); return th && th.style.transform.includes('translate3d(') && th.getBoundingClientRect().left > 40; })())", 5.0)
    session.wait_animations(".hg-segmented .hg-sliding-thumb", timeout=1.0)
    dk_slider_moved = bool(cdp.eval_js("(()=>{const th=document.querySelector('.hg-segmented .hg-sliding-thumb');return Boolean(th && th.style.transform.includes('translate3d(') && th.getBoundingClientRect().left > 40);})()"))

    cdp.eval_js("""document.querySelector('[data-testid="docker-tab-images"]').click()""")
    session.wait_u("""Boolean(document.querySelector('[data-testid="docker-image-row-jellyfin/jellyfin"]'))""")
    cdp.eval_js("""document.querySelector('[data-testid="docker-images-view"] input').focus()""")
    cdp.call("Input.insertText", {"text": "alpine:latest"})
    cdp.eval_js("""document.querySelector('[data-testid="docker-pull-image-btn"]').click()""")
    session.wait_u("""Boolean(document.querySelector('[data-testid="hg-notification-badge"]'))""")
    cdp.eval_js("""document.querySelector('[data-testid="hg-notification-bell-btn"]')?.click()""")
    session.wait_u("""Boolean(document.querySelector('[data-testid="hg-notification-panel"] [data-testid="docker-pull-operation-card"]'))""")
    session.esc()
    session.wait_u("""Boolean(!document.querySelector('[data-testid="hg-notification-panel"]'))""")
    session.finish_pull.set()
    session.wait_u("""Boolean(document.querySelector('[data-testid="docker-image-row-alpine"]'))""")

    cdp.eval_js("""document.querySelector('[data-testid="docker-tab-volumes"]').click()""")
    session.wait_u("""Boolean(document.querySelector('[data-testid="docker-volume-row-miot_data"]') && document.querySelector('[data-testid="docker-network-row-miot_internal"]'))""", 6.0)
    dk_topo_guards_ok = bool(cdp.eval_js("""(()=>{const pm=document.querySelector('[data-testid="docker-volume-remove-miot_data"]');const pn=document.querySelector('[data-testid="docker-network-remove-miot_internal"]');const uv=document.querySelector('[data-testid="docker-volume-remove-unused_cache"]');const un=document.querySelector('[data-testid="docker-network-remove-media_net"]');return Boolean(pm?.disabled && pn?.disabled && uv && !uv.disabled && un && !un.disabled);})()"""))
    cdp.eval_js("""document.querySelector('[data-testid="docker-open-create-volume-btn"]')?.click()""")
    session.wait_u("""Boolean(document.querySelector('[data-testid="docker-create-volume-dialog"]'))""", 5.0)
    cdp.eval_js("""document.querySelector('[data-testid="docker-create-volume-name-input"]')?.focus()""")
    cdp.call("Input.insertText", {"text": "smoke_vol"})
    cdp.eval_js("""document.querySelector('[data-testid="docker-create-volume-submit-btn"]')?.click()""")
    dk_vol_created_ok = session.wait_u("""Boolean(document.querySelector('[data-testid="docker-volume-row-smoke_vol"]') && !document.querySelector('[data-testid="docker-create-volume-dialog"]'))""", 6.0)
    session.snap("09a_desktop_chromium_docker_volumes_light", "desktop_chromium", full=True)
    cdp.eval_js("""document.querySelector('[data-testid="docker-volume-remove-smoke_vol"]')?.click()""")
    session.wait_u("""Boolean(document.querySelector('[data-testid="docker-remove-topology-dialog"]'))""", 5.0)
    cdp.eval_js("""document.querySelector('[data-testid="docker-remove-topology-confirm-btn"]')?.click()""")
    dk_vol_removed_ok = session.wait_u("""Boolean(!document.querySelector('[data-testid="docker-volume-row-smoke_vol"]') && !document.querySelector('[data-testid="docker-remove-topology-dialog"]'))""", 6.0)
    cdp.eval_js("document.querySelector('[data-testid=docker-volume-remove-unused_cache]').click()")
    confirm = "document.querySelector('[data-testid=docker-remove-topology-confirm-btn]')"
    session.wait_u(f"{confirm} && !{confirm}.disabled")
    session.cache_attached.set()
    cdp.eval_js(f"{confirm}.click()")
    session.wait_u(f"{confirm}?.disabled && {confirm}.textContent === '确认删除' && "
                   "document.querySelector('[data-testid=docker-remove-topology-dialog] .hg-modal-info-box')?.textContent.includes('jellyfin-hw')")
    session.esc()
    cdp.eval_js("document.getElementById('docker-open-create-network-btn').click()")
    session.wait_u("Boolean(document.getElementById('docker-create-network-name-input'))")
    for field, value in (("name", "smoke_net"), ("subnet", "172.29.8.0/24"), ("gateway", "172.29.8.1")):
        cdp.eval_js(f"document.getElementById('docker-create-network-{field}-input').focus()")
        cdp.call("Input.insertText", {"text": value})
    cdp.eval_js("document.querySelector('[data-testid=docker-create-network-submit-btn]').click()")
    net_row = "document.querySelector('[data-testid=docker-network-row-smoke_net]')"
    session.wait_u(f"{net_row}?.textContent.includes('172.29.8.1')")
    cdp.eval_js("document.querySelector('[data-testid=docker-network-remove-smoke_net]').click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=docker-remove-topology-dialog]'))")
    cdp.eval_js("document.querySelector('[data-testid=docker-remove-topology-confirm-btn]').click()")
    net_removed = session.wait_u(f"!{net_row} && !document.querySelector('[data-testid=docker-remove-topology-dialog]')")
    docker_volumes_networks_ok = bool(dk_topo_guards_ok and dk_vol_created_ok and dk_vol_removed_ok and net_removed)

    session.nav(session.app_url("webdav"), "[data-testid='webdav-saved-tasks'] [data-testid^='webdav-task-row-']")
    session.set_theme("light")
    session.wait_for_brand_logo()
    cdp.eval_js("document.getElementById('webdav-open-task-modal-btn')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"webdav-task-modal\"]'))", 5.0)
    wd_slider_ok = bool(cdp.eval_js("(()=>{const seg=document.querySelector('[data-testid=\"webdav-direction-segmented\"]');const th=seg?.querySelector('.hg-sliding-thumb');const dl=seg?.querySelector('[data-testid=\"webdav-direction-download\"]');if(!seg||!th||!dl)return false;dl.click();return th.getBoundingClientRect().width>30;})()"))
    session.wait_u("Boolean(document.querySelector('[data-testid=\"webdav-direction-segmented\"] .hg-sliding-thumb')?.style.transform.includes('translate3d('))", 5.0)
    session.wait_animations('[data-testid="webdav-direction-segmented"] .hg-sliding-thumb', timeout=1.0)
    wd_slider_moved = bool(wd_slider_ok and cdp.eval_js("(()=>{const th=document.querySelector('[data-testid=\"webdav-direction-segmented\"] .hg-sliding-thumb');return Boolean(th && th.style.transform.includes('translate3d('));})()"))
    cdp.eval_js("document.querySelector('[data-testid=\"webdav-direction-upload\"]')?.click()")
    session.wait_animations('[data-testid="webdav-direction-segmented"] .hg-sliding-thumb', timeout=1.0)
    cdp.eval_js("document.getElementById('webdav-select-nas-dir-btn')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"folder-browser-breadcrumbs\"]') && document.querySelector('[data-testid=\"folder-browser-refresh-btn\"]:not(:disabled)'))", 6.0)
    field = "document.querySelector('input[aria-label=新建子目录名称]')"
    cdp.eval_js(f"{field}.focus()")
    cdp.call("Input.insertText", {"text": "A/B"})
    session.wait_u(f"""(() => {{
        const el = {field}, error = document.getElementById(el.getAttribute('aria-describedby'));
        return el.getAttribute('aria-invalid') === 'true' && error?.getAttribute('role') === 'alert'
            && error.textContent.trim().length > 0;
    }})()""")
    cdp.eval_js(f"{field}.select()")
    cdp.call("Input.insertText", {"text": "valid"})
    session.wait_u(f"{field}.getAttribute('aria-invalid') === 'false' && !{field}.hasAttribute('aria-describedby')")
    # If opened in a child folder, navigate up to root first; wait until directory fetch settles before inspecting/clicking
    if cdp.eval_js("Boolean(document.querySelector('[data-testid=\"folder-browser-up-btn\"]:not(:disabled)'))"):
        cdp.eval_js("document.querySelector('[data-testid=\"folder-browser-up-btn\"]')?.click()")
        session.wait_u("Boolean(document.querySelector('[data-testid=\"folder-browser-refresh-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-browser-up-btn\"]')?.disabled && document.querySelector('[data-testid=\"folder-item-/nas/pool0/u10001/data/Photos\"]:not(:disabled)'))", 5.0)
    session.wait_u("Boolean(document.querySelector('[data-testid=\"folder-browser-refresh-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-item-/nas/pool0/u10001/data/Photos\"]:not(:disabled)'))", 5.0)
    fb_root_ok = bool(cdp.eval_js("Boolean(document.querySelector('[data-testid=\"folder-browser-breadcrumbs\"]') && !document.querySelector('[data-testid=\"folder-browser-selected-path\"]') && document.querySelector('[data-testid=\"folder-browser-action-bar\"]') && document.querySelector('[data-testid=\"folder-browser-up-btn\"]')?.disabled && document.querySelector('[data-testid=\"folder-browser-refresh-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-browser-copy-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-item-/nas/pool0/u10001/data/Photos\"]:not(:disabled)') && !document.querySelector('[data-testid=\"folder-item-/nas/pool0/u10001/data/Photos/2026\"]'))"))
    cdp.eval_js("document.querySelector('[data-testid=\"folder-item-/nas/pool0/u10001/data/Photos\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"folder-browser-refresh-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-browser-up-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-item-/nas/pool0/u10001/data/Photos/2026\"]:not(:disabled)'))", 5.0)
    cdp.eval_js("document.querySelector('[data-testid=\"folder-browser-up-btn\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"folder-browser-refresh-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-browser-up-btn\"]')?.disabled)", 5.0)
    folder_hierarchy_ok = bool(fb_root_ok)
    session.snap("10_desktop_chromium_webdav_nested_modal_light", "desktop_chromium")
    session.esc()
    nested_escape = bool(session.wait_u("Boolean(document.querySelector('[data-testid=\"webdav-task-modal\"]') && !document.querySelector('[data-testid=\"folder-browser-dialog\"]'))", 5.0))
    session.esc()
    session.wait_u("Boolean(!document.querySelector('[data-testid=\"webdav-task-modal\"]'))", 5.0)
    cdp.eval_js("document.querySelector('[data-testid^=\"webdav-edit-conn-\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"webdav-conn-modal\"]'))", 5.0)
    wd_edit_modal_ok = bool(cdp.eval_js("""(()=>{const dlg=document.querySelector('[data-testid="webdav-conn-modal"]');if(!dlg)return false;const txt=dlg.textContent||'';const hint=dlg.querySelector('[data-testid="webdav-conn-password-hint"]')?.textContent||'';return txt.includes('编辑远程 WebDAV 连接') && txt.includes('0600') && !txt.includes('凭据加密存储') && hint.includes('留空保持当前已保存密码不变');})()"""))
    cdp.eval_js("""(()=>{const el=document.getElementById('webdav-conn-name-input');if(el){el.focus();el.select();}})()""")
    cdp.call("Input.insertText", {"text": "家庭备份盘-已编辑"})
    session.snap("10a_desktop_chromium_webdav_edit_conn_light", "desktop_chromium")
    cdp.eval_js("document.querySelector('[data-testid=\"webdav-conn-save-btn\"]')?.click()")
    wd_edit_saved_ok = session.wait_u("""Boolean(!document.querySelector('[data-testid="webdav-conn-modal"]') && (document.body.innerText||'').includes('家庭备份盘-已编辑') && document.querySelector('[data-testid^="webdav-task-row-"]') && document.querySelector('[data-testid^="webdav-run-task-"]:not(:disabled)'))""", 6.0)
    webdav_edit_conn_ok = bool(wd_edit_modal_ok and wd_edit_saved_ok)
    cdp.eval_js("""document.querySelector('[data-testid^="webdav-run-task-"]').click()""")
    wd_running = session.wait_u("""document.querySelector('[data-testid^="webdav-run-task-"]')?.textContent.includes('同步中')""", 6.0)
    session.finish_webdav_copy.set()
    wd_finished = session.wait_u("""(() => {
        const row = document.querySelector('[data-testid^="webdav-task-row-"]');
        return row?.textContent.includes('刚刚完成') && !row.querySelector('[data-testid^="webdav-delete-task-"]').disabled;
    })()""", 10.0)
    webdav_auto_completion_ok = bool(wd_running and wd_finished)

    # Pure Mock UI flow regression: referenced connection -> 409 kept in modal -> cancel (0 changes);
    # delete task & connection -> row removed & keyboard focus stays in list area.
    wd_conn_del_btn_id = cdp.eval_js("document.querySelector('[data-testid^=\"webdav-delete-conn-\"]')?.id || ''")
    cdp.eval_js("document.querySelector('[data-testid^=\"webdav-delete-conn-\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"confirm-action-dialog\"]'))", 5.0)
    wd_conn_copy_ok = bool(cdp.eval_js("""(()=>{const dlg=document.querySelector('[data-testid="confirm-action-dialog"]');const txt=dlg?.textContent||'';return txt.includes('若仍有传输任务引用此连接，须先清理关联任务后才能删除') && !txt.includes('依赖该连接的传输任务将无法继续同步');})()"""))
    cdp.eval_js("document.querySelector('[data-testid=\"confirm-action-confirm-btn\"]')?.click()")
    wd_conn_in_use_ok = session.wait_u("""(()=>{const dlg=document.querySelector('[data-testid="confirm-action-dialog"]');const err=dlg?.querySelector('[data-testid="confirm-action-error"]');return Boolean(dlg && err?.getAttribute('role')==='alert' && (err.textContent||'').includes('先删除关联任务'));})()""", 5.0)
    cdp.eval_js("document.querySelector('[data-testid=\"confirm-action-cancel-btn\"]')?.click()")
    wd_conn_cancel_ok = session.wait_u(f"Boolean(!document.querySelector('[data-testid=\"confirm-action-dialog\"]') && document.getElementById({json.dumps(wd_conn_del_btn_id)}) && document.activeElement?.id === {json.dumps(wd_conn_del_btn_id)})", 5.0)
    cdp.eval_js("document.querySelector('[data-testid^=\"webdav-delete-task-\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"confirm-action-dialog\"]'))", 5.0)
    cdp.eval_js("document.querySelector('[data-testid=\"confirm-action-confirm-btn\"]')?.click()")
    wd_task_del_focus_ok = session.wait_u("Boolean(!document.querySelector('[data-testid=\"confirm-action-dialog\"]') && !document.querySelector('[data-testid^=\"webdav-task-row-\"]') && document.activeElement?.id === 'webdav-open-task-modal-btn')", 6.0)
    cdp.eval_js("document.querySelector('[data-testid^=\"webdav-delete-conn-\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"confirm-action-dialog\"]'))", 5.0)
    cdp.eval_js("document.querySelector('[data-testid=\"confirm-action-confirm-btn\"]')?.click()")
    wd_conn_del_focus_ok = session.wait_u("Boolean(!document.querySelector('[data-testid=\"confirm-action-dialog\"]') && !document.querySelector('[data-testid^=\"webdav-delete-conn-\"]') && document.activeElement?.id === 'webdav-open-conn-modal-btn')", 6.0)
    webdav_confirm_delete_ok = bool(wd_conn_copy_ok and wd_conn_in_use_ok and wd_conn_cancel_ok and wd_task_del_focus_ok and wd_conn_del_focus_ok)

    session.nav(session.app_url("qbittorrent"), "[data-testid='download-task-list'] .hg-dm-drive-card")
    session.set_theme("dark")
    session.wait_u("Boolean(document.querySelector('[data-testid^=\"download-task-error-\"]'))", 6.0)
    session.wait_for_brand_logo()
    session.snap("11_desktop_chromium_download_dark", "desktop_chromium", full=True)
    dl_error_card_ok = bool(cdp.eval_js("""(()=>{const errEl=document.querySelector('[data-testid^="download-task-error-"]');const card=errEl?.closest('.hg-dl-task-card');if(!errEl||!card)return false;const badge=card.querySelector('.hg-dl-status-badge');const retryBtn=card.querySelector('[data-testid^="download-toggle-pause-"]');const txt=card.textContent||'';const matches=txt.match(/文件缺失/g)||[];return Boolean(badge && badge.textContent?.trim()==='异常' && badge.classList.contains('is-danger') && retryBtn && retryBtn.textContent?.trim()==='重试' && matches.length===1);})()"""))
    no_waiting_rate_copy_ok = bool(cdp.eval_js("!((document.body.innerText||'').includes('等待传输速率'))"))
    dl_dark_btn_ok = bool(cdp.eval_js("(()=>{if(document.querySelector('.hg-theme-switch'))return false;const bs=[...document.querySelectorAll('.hg-btn')];const th=document.querySelector('[data-testid=\"download-status-segmented\"] .hg-sliding-thumb');return Boolean(bs.length>0 && bs.every((el)=>{const s=getComputedStyle(el);return s.backgroundImage.includes('gradient') && s.boxShadow!=='none' && s.backgroundColor!=='rgba(0, 0, 0, 0)';}) && th && th.getBoundingClientRect().width>20);})()"))
    glass_buttons_ok = bool(dk_btn_and_slider_ok and dl_dark_btn_ok)
    spring_slider_ok = bool(hub_slider_ok and dk_slider_moved and wd_slider_moved)
    cdp.eval_js("document.getElementById('download-open-new-task-btn')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"download-url-input\"]'))", 5.0)
    dl_hints_ok = bool(cdp.eval_js("""(()=>{const lbl=document.querySelector('label[for="download-url-input"]')?.textContent||'';const inp=document.querySelector('[data-testid="download-url-input"]');const ph=inp?.getAttribute('placeholder')||'';return lbl.includes('magnet:?') && lbl.includes('HTTP / HTTPS') && !lbl.includes('FTP') && !lbl.includes('种子特征码') && !ph.includes('FTP');})()"""))
    draft_url = "https://example.org/pending.torrent"
    cdp.eval_js("document.getElementById('download-url-input').focus()")
    cdp.call("Input.insertText", {"text": draft_url})
    size = f"document.querySelector('[data-testid=download-task-size-{session.active_task['id']}]').textContent"
    previous_size = cdp.eval_js(size)
    session.qb_driver.downloaded_bytes += 100_000_000
    session.wait_u(f"{size} !== {json.dumps(previous_size)}", 10.0)
    assert cdp.eval_js("document.getElementById('download-url-input').value") == draft_url
    session.esc()
    download_error_state_ok = bool(dl_error_card_ok and dl_hints_ok)
    cdp.eval_js("document.querySelector('[data-testid=\"download-nat-open-modal-btn\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"download-nat-uac-checkbox\"]'))", 5.0)
    download_nat_checkbox_ok = bool(cdp.eval_js("(()=>{const inp=document.querySelector('[data-testid=\"download-nat-uac-checkbox\"]');const box=inp?.closest('label')?.querySelector('.hg-check-box');if(!box)return false;const r=box.getBoundingClientRect();const cs=getComputedStyle(box);return r.width>=16 && r.height>=16 && cs.display!=='none' && cs.visibility!=='hidden';})()"))
    session.esc()

    session.nav(session.app_url("115sync"), "[data-testid='cloudsync-appid-input']")
    session.set_theme("dark")
    session.wait_for_brand_logo()
    cdp.eval_js("document.querySelector('[data-testid=\"cloudsync-appid-input\"]')?.focus()")
    cdp.call("Input.insertText", {"text": "115-open-884210"})
    cdp.eval_js("document.querySelector('[data-testid=\"cloudsync-verify-continue-btn\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"cloudsync-qr-quiet-box\"] svg path'))", 6.0)
    session.snap("12_desktop_chromium_cloudsync_qr_dark", "desktop_chromium", full=True)
    session.gw_115.next_poll_result = {"status": "authorized", "accountId": "115-acct", "accountName": "主账号", "accessToken": "wt-tok", "refreshToken": "wt-ref"}
    cdp.eval_js("document.querySelector('[data-testid=\"cloudsync-qr-poll-btn\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"cloudsync-connected-badge\"]'))", 6.0)
    cdp.eval_js("document.getElementById('cloudsync-open-logout-modal-btn')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"cloudsync-logout-wipe-checkbox\"]'))", 5.0)

    session.nav(session.app_url("motrix"), "[data-testid='download-task-list']")
    session.set_theme("light")
    session.wait_for_brand_logo(False, "/icon.png")
    mx_probe = cdp.eval_js(AUDIT_PROBE_JS)
    mx_logo_err = _brand_logo_error("motrix", mx_probe.get("innerChecks", {}).get("brandLogo") if isinstance(mx_probe, dict) else None, "/icon.png")

    session.nav(session.app_url("aliyundrivesync"), "[data-testid='cloudsync-appid-input']")
    session.set_theme("light")
    session.wait_for_brand_logo(False, "/icon.svg")
    ali_probe = cdp.eval_js(AUDIT_PROBE_JS)
    ali_logo_err = _brand_logo_error("aliyundrivesync", ali_probe.get("innerChecks", {}).get("brandLogo") if isinstance(ali_probe, dict) else None, "/icon.svg")

    return {
        "modalBlurAndZeroJitterVerified": modal_blur_and_jitter_ok,
        "pluginInfoStorageVerified": plugin_info_storage_ok,
        "pinnedIndicatorAndToastVerified": pinned_indicator_toast_ok,
        "dockerVolumesNetworksVerified": docker_volumes_networks_ok,
        "folderBrowserHierarchyVerified": folder_hierarchy_ok,
        "nestedEscapeSingleLayerDismissal": nested_escape,
        "webdavEditConnVerified": webdav_edit_conn_ok,
        "webdavAutoCompletionVerified": webdav_auto_completion_ok,
        "webdavConfirmDeleteVerified": webdav_confirm_delete_ok,
        "noWaitingRateCopyVerified": no_waiting_rate_copy_ok,
        "glassButtonsVerified": glass_buttons_ok,
        "springSliderVerified": spring_slider_ok,
        "downloadErrorStateVerified": download_error_state_ok,
        "downloadNatCheckboxVerified": download_nat_checkbox_ok,
        "_mx_logo_err": mx_logo_err,
        "_ali_logo_err": ali_logo_err,
    }


def _run_env4_mobile_chromium(session: _WalkthroughSession, *, nvr_shadow_ok: bool) -> dict[str, Any]:
    cdp = session.cdp
    # ENV 4: Mobile Chromium (Wheel Picker + Mobile PCBackup)
    session.set_env(390, 844, 3.0, True, "light")
    session.nav(session.app_url("dockerctl"), "[data-testid='docker-tab-images']")
    session.set_theme("light")
    cdp.eval_js("document.querySelector('[data-testid=\"docker-tab-images\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"docker-images-view\"] .hg-dm-docker-row'))", 5.0)
    mobile_docker_images_wrap_ok = bool(cdp.eval_js("""(() => {
        const panel = document.querySelector('.hg-dm-panel');
        const view = document.querySelector('[data-testid="docker-images-view"]');
        if (!panel || !view) return false;
        const pr = panel.getBoundingClientRect();
        const rows = [...view.querySelectorAll('.hg-dm-docker-row')];
        const names = [...view.querySelectorAll('.hg-dm-docker-name')];
        const metas = [...view.querySelectorAll('.hg-dm-docker-meta')];
        const hasLong = names.some((n) => (n.textContent || '').includes('registry.cn-hangzhou.aliyuncs.com/'));
        const fits = (el) => { const r = el.getBoundingClientRect(); return r.right <= pr.right + 1 && r.left >= pr.left - 1; };
        return window.innerWidth <= 390 && document.documentElement.scrollWidth <= 390 && rows.length >= 2 && hasLong && rows.every(fits) && names.every(fits) && metas.every(fits);
    })()"""))
    cdp.eval_js("document.querySelector('[data-testid=\"docker-image-sort-picker-trigger\"]')?.click()")
    sort_picker_fs_ok = session.picker_fills_viewport("docker-image-sort-picker")
    session.snap("13_mobile_chromium_wheel_picker_light", "mobile_chromium")
    cdp.eval_js("document.querySelector('[data-testid=\"docker-image-sort-picker-sheet-cancel\"]')?.click()")
    session.wait_u("Boolean(!document.querySelector('[data-testid=\"docker-image-sort-picker-sheet-backdrop\"]'))", 5.0)

    cdp.eval_js("document.querySelector('[data-testid=\"docker-tab-containers\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-trigger\"]'))", 5.0)
    cdp.eval_js("document.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-trigger\"]')?.click()")
    restart_picker_fullscreen = session.picker_fills_viewport("docker-restart-picker-jellyfin-hw")
    restart_picker_ok = restart_picker_fullscreen and bool(cdp.eval_js("""(() => {
        const title = document.querySelector('[data-testid="docker-restart-picker-jellyfin-hw-sheet"] .hg-picker-sheet-title');
        return title?.textContent?.trim() === '设置重启策略' && title.getBoundingClientRect().height <= 30;
    })()"""))
    session.snap("13a_mobile_chromium_restart_picker_light", "mobile_chromium")
    cdp.eval_js("document.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-sheet-cancel\"]')?.click()")
    session.wait_u("Boolean(!document.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-sheet-backdrop\"]'))", 5.0)

    session.nav(session.app_url("pcbackup"), "[data-testid='pcbackup-jobs-list'] .hg-dm-drive-card")
    session.set_theme("light")
    session.wait_for_brand_logo()
    session.snap("14_mobile_chromium_pcbackup_guidance_light", "mobile_chromium", full=True)
    pcbackup_companion_ok = bool(cdp.eval_js("Boolean(document.querySelector('[data-testid=\"pcbackup-companion-release-box\"]')?.textContent?.includes('Windows 备份伴侣') && document.querySelector('[data-testid=\"pcbackup-devices-list\"]')?.textContent?.includes('Studio-PC') && !(document.body.innerText||'').includes('免填'))"))
    cdp.eval_js("document.querySelector('[data-testid=\"pcbackup-schedule-picker-trigger\"]')?.click()")
    pcbackup_picker_fs_ok = session.picker_fills_viewport("pcbackup-schedule-picker")
    cdp.eval_js("document.querySelector('[data-testid=\"pcbackup-schedule-picker-sheet-cancel\"]')?.click()")
    session.wait_u("Boolean(!document.querySelector('[data-testid=\"pcbackup-schedule-picker-sheet-backdrop\"]'))", 5.0)
    mobile_picker_fullscreen_ok = bool(sort_picker_fs_ok and restart_picker_ok and pcbackup_picker_fs_ok)
    session.set_env(1440, 900, 1.0, False, "light")
    cdp.eval_js("document.querySelector('[data-testid=\"pcbackup-open-pairing-btn\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"pcbackup-pairing-dialog\"]'))", 5.0)
    cdp.eval_js("document.querySelector('[data-testid=\"pcbackup-generate-pairing-btn\"]')?.click()")
    pairing_bundle_ok = session.wait_u("Boolean((document.querySelector('[data-testid=\"pcbackup-pairing-bundle-text\"]')?.value||'').startsWith('XMHUB-PAIR-V1:'))", 5.0)
    pcbackup_companion_ok = bool(pcbackup_companion_ok and pairing_bundle_ok)
    session.esc()

    session.nav(session.app_url("nvr"), "[data-testid='nvr-workbench']")
    session.set_theme("dark")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"nvr-onboarding-card\"]'))", 5.0)
    cdp.eval_js("document.querySelector('[data-testid=\"nvr-add-camera-btn\"]')?.click()")
    nvr_cam_modal_open = session.wait_u("Boolean(document.querySelector('[data-testid=\"nvr-camera-modal\"]'))", 5.0)
    session.snap("15_desktop_chromium_nvr_camera_modal_dark", "desktop_chromium")
    session.esc()
    nvr_cam_modal_closed = session.wait_u("Boolean(!document.querySelector('[data-testid=\"nvr-camera-modal\"]'))", 5.0)
    cdp.eval_js("document.querySelector('[data-testid=\"nvr-tab-storage\"]')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"nvr-storage-engine-view\"]'))", 5.0)
    cdp.eval_js("document.querySelector('[data-testid=\"nvr-browse-storage-dir-btn\"]')?.click()")
    nvr_folder_open = session.wait_u("Boolean(document.querySelector('[data-testid=\"folder-browser-dialog\"]'))", 5.0)
    session.esc()
    nvr_folder_closed = session.wait_u("Boolean(!document.querySelector('[data-testid=\"folder-browser-dialog\"]'))", 5.0)

    # A trailing space is part of the selected library name on the NAS.
    # Keep its trimmed sibling valid so an accidental redirect would also succeed.
    (session.nvr_sandbox.data_root / "Recordings").mkdir()
    library = session.nvr_sandbox.data_root / ("Recordings " if sys.platform != "win32" else "Recordings")
    library.mkdir(exist_ok=True)
    recording_dir = f"{session.nvr_sandbox.default_logical_root}/{library.name}"
    cdp.eval_js("document.getElementById('nvr-browse-storage-dir-btn').click()")
    folder = f"""document.querySelector('[data-testid="folder-item-{recording_dir}"]:not(:disabled)')"""
    session.wait_u(f"Boolean({folder})")
    cdp.eval_js(f"{folder}.click()")
    session.wait_u(f"document.querySelector('.hg-folder-crumb.is-current')?.title === {json.dumps(recording_dir)}"
                   " && Boolean(document.querySelector('[data-testid=folder-browser-confirm]:not(:disabled)'))")
    cdp.eval_js("document.querySelector('[data-testid=folder-browser-confirm]').click()")
    session.wait_u(f"document.querySelector('[data-testid=nvr-storage-dir-input]')?.value === {json.dumps(recording_dir)}")
    cdp.eval_js("document.querySelector('[data-testid=nvr-save-storage-btn]').click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=nvr-save-storage-btn]:not(:disabled)'))")
    if session.nvr_engine.recording_root() != library:
        raise AssertionError("NVR saved a different library than the selected folder")

    cdp.eval_js("document.querySelector('[data-testid=\"nvr-tab-recordings\"]')?.click()")
    nvr_recordings_ok = session.wait_u("Boolean(document.querySelector('[data-testid=\"nvr-recordings-view\"]'))", 5.0)
    nvr_time_inputs_ok = bool(nvr_recordings_ok and cdp.eval_js("""(() => {
      const inputs = [...document.querySelectorAll('[data-testid="nvr-recordings-view"] .hg-time-field input')]
        .filter((el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
      return inputs.length >= 6 && inputs.every((el) => { const r = el.getBoundingClientRect(); return r.width >= 24 && r.height >= 24; });
    })()"""))

    _seed_nvr_playback_fixture(session.nvr_engine, library)
    session.nav(session.app_url("nvr"), "[data-testid='nvr-workbench']")
    session.set_theme("dark")
    cdp.eval_js("document.querySelector('[data-testid=\"nvr-tab-playback\"]')?.click()")
    nvr_playback_dark_ok = session.wait_u(
        "Boolean(document.querySelector('[data-testid=\"nvr-playback-view\"] .hg-nvr-dates-rail button[aria-pressed=\"true\"]'))",
        6.0,
    )
    session.snap("15a_desktop_chromium_nvr_playback_dark", "desktop_chromium", full=True)

    session.set_env(390, 844, 3.0, True, "light")
    session.nav(session.app_url("nvr"), "[data-testid='nvr-workbench']")
    session.set_theme("light")
    cdp.eval_js("document.querySelector('[data-testid=\"nvr-tab-playback\"]')?.click()")
    nvr_playback_light_ok = session.wait_u(
        "Boolean(document.querySelector('[data-testid=\"nvr-playback-view\"] .hg-nvr-dates-rail button[aria-pressed=\"true\"]'))",
        6.0,
    )
    session.snap("16a_mobile_chromium_nvr_playback_light", "mobile_chromium", full=True)
    nvr_playback_ok = bool(nvr_playback_dark_ok and nvr_playback_light_ok)
    cdp.eval_js("document.querySelector('[data-testid=\"nvr-tab-cameras\"]')?.click()")
    nvr_cameras_ok = session.wait_u("Boolean(document.querySelector('[data-testid=\"nvr-cameras-view\"]'))", 5.0)
    session.snap("16_mobile_chromium_nvr_cameras_light", "mobile_chromium", full=True)
    nvr_workbench_ok = bool(
        nvr_shadow_ok
        and nvr_cam_modal_open
        and nvr_cam_modal_closed
        and nvr_folder_open
        and nvr_folder_closed
        and nvr_time_inputs_ok
        and nvr_playback_ok
        and nvr_cameras_ok
    )

    session.nav(session.app_url("qbittorrent"), "[data-testid='download-managed-engine-panel']")
    session.set_theme("light")
    session.wait_for_brand_logo()
    session.wait_u("document.querySelectorAll('[data-testid=\"download-managed-engine-panel\"] .hg-wb-actions button').length >= 2", 5.0)
    session.snap("14a_mobile_chromium_download_light", "mobile_chromium", full=True)
    mobile_download_wrap_ok = bool(cdp.eval_js("""(()=>{const panel=document.querySelector('[data-testid="download-managed-engine-panel"]');if(!panel)return false;const pr=panel.getBoundingClientRect();const btns=[...panel.querySelectorAll('.hg-wb-actions button')];const ov=Math.max(0, document.documentElement.scrollWidth - window.innerWidth);return btns.length>=2 && ov===0 && btns.every(b=>{const r=b.getBoundingClientRect();return r.right<=pr.right+1 && r.left>=pr.left-1;});})()"""))
    cdp.eval_js("window.__hgShowToast?.('操作已完成，测试底部通知避让确认按钮')")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"hg-toast-banner\"]:not([hidden])'))", 5.0)
    cdp.eval_js("document.getElementById('download-open-new-task-btn')?.click()")
    session.wait_u("Boolean(document.querySelector('[data-testid=\"download-submit-task-btn\"]'))", 5.0)
    mobile_modal_toast_avoidance_ok = bool(cdp.eval_js("""(() => {
      const toast = document.querySelector('[data-testid="hg-toast-banner"]:not([hidden])');
      const btn = document.querySelector('[data-testid="download-submit-task-btn"]');
      if (!toast || !btn) return false;
      const tr = toast.getBoundingClientRect();
      const br = btn.getBoundingClientRect();
      if (tr.height <= 0 || br.height <= 0) return false;
      const noOverlap = tr.bottom <= br.top - 1 || tr.top >= br.bottom + 1;
      const hit = document.elementFromPoint(br.left + br.width / 2, br.top + br.height / 2);
      return Boolean(noOverlap && hit && (hit === btn || btn.contains(hit)));
    })()"""))
    session.esc()
    session.wait_u("Boolean(!document.querySelector('[data-testid=\"download-submit-task-btn\"]'))", 5.0)

    return {
        "mobileDockerImagesWrapVerified": mobile_docker_images_wrap_ok,
        "mobilePickerFullscreenVerified": mobile_picker_fullscreen_ok,
        "pcbackupCompanionAndPairingVerified": pcbackup_companion_ok,
        "nvrWorkbenchVerified": nvr_workbench_ok,
        "mobileDownloadWrapVerified": mobile_download_wrap_ok,
        "mobileModalToastAvoidanceVerified": mobile_modal_toast_avoidance_ok,
    }
