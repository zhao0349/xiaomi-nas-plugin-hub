"""Audit probe JS, inner-check validators, diagnostics ZIP check, and walkthrough session."""

from __future__ import annotations

import json
from pathlib import Path
import threading
import time
import zipfile
from typing import Any

from hub.diagnostics import build_diagnostics_filename
from hub.installer import HubInstaller
from hub.security import DataPoolSandbox
from hub.server import COOKIE_NAME
from scripts.chromium_cdp import CDPClient
from scripts.ui_smoke_session import BrowserWalkthroughSession


AUDIT_PROBE_JS = r"""
(() => {
  const parseRgba = (s) => { const m = (s || '').match(/rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*[,/]\s*([\d.]+))?\s*\)/i); return m ? [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])] : [0,0,0,0]; };
  const blend = (fg, bg) => { const a = fg[3] + bg[3] * (1 - fg[3]); return a <= 0 ? [255,255,255,0] : [(fg[0]*fg[3]+bg[0]*bg[3]*(1-fg[3]))/a, (fg[1]*fg[3]+bg[1]*bg[3]*(1-fg[3]))/a, (fg[2]*fg[3]+bg[2]*bg[3]*(1-fg[3]))/a, a]; };
  const lum = (rgb) => { const c = rgb.slice(0,3).map((v)=>{const s=v/255;return s<=0.03928?s/12.92:Math.pow((s+0.055)/1.055,2.4);}); return 0.2126*c[0]+0.7152*c[1]+0.0722*c[2]; };
  const contrastRatio = (c1, c2) => (Math.max(lum(c1), lum(c2)) + 0.05) / (Math.min(lum(c1), lum(c2)) + 0.05);
  const effectiveBg = (el) => {
    const layers = []; let cur = el;
    const segItem = el.closest && el.closest('.hg-segmented-item.is-selected, .hg-segmented-item.is-active, .hg-segmented-btn.is-selected, .hg-segmented-btn.is-active');
    const segGroup = segItem && segItem.closest('.hg-segmented.has-sliding-thumb, .hg-segmented-group.has-sliding-thumb');
    const thumb = segGroup && segGroup.querySelector(':scope > .hg-sliding-thumb');
    const thumbBg = thumb ? parseRgba(getComputedStyle(thumb).backgroundColor) : null;
    const nvrDateBtn = el.closest && el.closest('.hg-nvr-dates-rail button[aria-pressed="true"]');
    const nvrDateBefore = nvrDateBtn ? getComputedStyle(nvrDateBtn, '::before') : null;
    const nvrDateBg = (nvrDateBefore && nvrDateBefore.content !== 'none' && nvrDateBefore.display !== 'none' && nvrDateBefore.visibility !== 'hidden')
      ? parseRgba(nvrDateBefore.backgroundColor) : null;
    while (cur && cur.nodeType === 1) {
      if (cur === nvrDateBtn && nvrDateBg && nvrDateBg[3] > 0) {
        layers.push(nvrDateBg);
        if (nvrDateBg[3] >= 0.999) break;
      }
      const bg = parseRgba(getComputedStyle(cur).backgroundColor);
      if (bg[3] > 0) layers.push(bg);
      if (bg[3] >= 0.999) break;
      if (cur === segItem && thumbBg && thumbBg[3] > 0) {
        layers.push(thumbBg);
        if (thumbBg[3] >= 0.999) break;
      }
      cur = cur.parentElement || (cur.getRootNode && cur.getRootNode().host) || null;
    }
    const rootBg = parseRgba(getComputedStyle((el.ownerDocument && el.ownerDocument.body) || document.body).backgroundColor);
    let acc = rootBg[3] > 0 ? rootBg : [242,245,249,1];
    for (let i = layers.length - 1; i >= 0; i--) acc = blend(layers[i], acc);
    return acc;
  };
  const isBoxRendered = (el) => {
    if (!el || el.hidden) return false; let cur = el;
    while (cur && cur.nodeType === 1) { if (cur.hidden) return false; const st = getComputedStyle(cur); if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false; cur = cur.parentElement || (cur.getRootNode && cur.getRootNode().host) || null; }
    const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0;
  };
  const isVisible = (el) => Boolean(isBoxRendered(el) && !el.closest('[aria-hidden="true"]'));
  const roots = [document];
  const mpv = document.getElementById('managedPluginView');
  if (mpv && mpv.shadowRoot && !mpv.hidden) { roots.push(mpv.shadowRoot); }
  const hasAccName = (el, rDoc) => {
    if (el.getAttribute('aria-label')?.trim()) return true;
    const lb = el.getAttribute('aria-labelledby')?.trim();
    if (lb && (rDoc.getElementById ? rDoc.getElementById(lb) : document.getElementById(lb))?.textContent?.trim()) return true;
    if (el.id && (rDoc.querySelector(`label[for="${CSS.escape(el.id)}"]`) || document.querySelector(`label[for="${CSS.escape(el.id)}"]`))?.textContent?.trim()) return true;
    return Boolean(el.closest('label')?.textContent?.trim() || (el.tagName === 'BUTTON' && el.textContent?.trim()) || el.getAttribute('title')?.trim());
  };
  const unlabeledControls = [], clippedButtons = [], contrastWarnings = []; const innerChecks = {};
  for (const root of roots) {
    for (const el of root.querySelectorAll('button, input:not([type="hidden"]), select, textarea')) {
      if (!isVisible(el)) continue;
      if (!hasAccName(el, root)) unlabeledControls.push({ tag: el.tagName.toLowerCase(), id: el.id || '', className: el.className || '' });
      if (el.tagName === 'BUTTON' && getComputedStyle(el).overflowX === 'hidden' && el.scrollWidth > el.clientWidth + 2) clippedButtons.push({ text: el.textContent?.trim().slice(0, 40) });
    }
    for (const dlg of root.querySelectorAll('[role="dialog"]')) { if (isVisible(dlg) && dlg.getAttribute('aria-modal') !== 'true') unlabeledControls.push({ tag: 'dialog-missing-aria-modal' }); }
    for (const sel of ['.hg-brand-title', '.hg-plugin-title', '.hg-plugin-summary', '.hg-status-label', '.hg-dm-card-label', '.hg-dm-card-sub', '.hg-dm-status-pill', '.hg-field-label', '.hg-btn', '.hg-official-normal-label', '.hg-official-count-btn', '.hg-official-abnormal-pill', '.hg-segmented-item.is-selected .hg-segmented-count', '.hg-chart-readout-val', '.hg-nvr-dates-rail button[aria-pressed=true]']) {
      const n = root.querySelector(sel); if (!n || !isVisible(n)) continue;
      const bg = effectiveBg(n), fg = blend(parseRgba(getComputedStyle(n).color), bg), fs = parseFloat(getComputedStyle(n).fontSize || '14');
      const ratio = Number(contrastRatio(fg, bg).toFixed(2)), minRatio = fs >= 18 ? 3.0 : 4.5;
      if (ratio < minRatio) contrastWarnings.push({ selector: sel, ratio, minRatio });
    }
    // The container row has a recessed background; its enabled selector should sit raised with a flat subtle boundary.
    const rp = root.querySelector('.hg-docker-container-row .hg-picker-trigger:not(:disabled)');
    if (rp && isVisible(rp)) {
      const style = getComputedStyle(rp), parentBg = effectiveBg(rp.parentElement), fill = effectiveBg(rp);
      innerChecks.restartPickerContrast = {
        raised: lum(fill) > lum(parentBg),
        hasSubtleBorder: parseFloat(style.borderTopWidth) > 0 &&
          style.borderTopStyle !== 'none' && style.borderTopStyle !== 'hidden' &&
          parseRgba(style.borderTopColor)[3] > 0,
        hasElevation: style.boxShadow !== 'none'
      };
    }
    const si = root.querySelector('.hg-search-input'), sc = root.querySelector('.hg-search-clear');
    if (si && sc && isBoxRendered(si) && isBoxRendered(sc)) {
      const ir = si.getBoundingClientRect(), cr = sc.getBoundingClientRect();
      innerChecks.searchClearInside = { withinHorizontalBounds: cr.left >= ir.left && cr.right <= ir.right + 1, withinVerticalBounds: cr.top >= ir.top - 1 && cr.bottom <= ir.bottom + 1, centerDeltaY: Number(Math.abs((ir.top + ir.height / 2) - (cr.top + cr.height / 2)).toFixed(2)) };
    }
    const ut = root.querySelector('.hg-ups-slider');
    if (ut && isBoxRendered(ut)) {
      const tr = ut.getBoundingClientRect(), bs = getComputedStyle(ut, '::before');
      const tw = parseFloat(bs.width || '0'), th = parseFloat(bs.height || '0'), tl = parseFloat(bs.left || '0'), tt = parseFloat(bs.top || '0');
      innerChecks.upsToggle = { trackWidth: Number(tr.width.toFixed(1)), trackHeight: Number(tr.height.toFixed(1)), thumbFitsTrack: tw > 0 && th > 0 && tl >= 0 && tt >= 0 && tw <= tr.width && th <= tr.height };
    }
    const wv = root.querySelector('.hg-wheel-viewport'), wl = root.querySelector('.hg-wheel-lens'), wc = root.querySelector('.hg-wheel-row.is-center');
    if (wv && wl && wc && isBoxRendered(wv) && isBoxRendered(wl) && isBoxRendered(wc)) {
      const vr = wv.getBoundingClientRect(), lr = wl.getBoundingClientRect(), ir = wc.getBoundingClientRect();
      innerChecks.wheelLensAlignment = { rowCount: wv.querySelectorAll('.hg-wheel-row').length, lensHeight: Number(lr.height.toFixed(1)), itemHeight: Number(ir.height.toFixed(1)), deltaY: Number(Math.abs((lr.top + lr.height/2) - (ir.top + ir.height/2)).toFixed(2)), lensInsideViewport: lr.top >= vr.top - 1 && lr.bottom <= vr.bottom + 1 };
    }
    const qf = root.querySelector('.hg-qr-quiet-box');
    if (qf && isBoxRendered(qf)) innerChecks.qrFrameBg = getComputedStyle(qf).backgroundColor;
    const cw = root.querySelector('.hg-chart-recessed-well'), cs = root.querySelector('.hg-chart-svg'), cr = root.querySelector('.hg-chart-readout'), csh = root.querySelector('.hg-chart-shell');
    if (cw && isBoxRendered(cw)) {
      const wr = cw.getBoundingClientRect(), sr = cs && isBoxRendered(cs) ? cs.getBoundingClientRect() : null, rr = cr && isBoxRendered(cr) ? cr.getBoundingClientRect() : null, sh = csh && isBoxRendered(csh) ? csh.getBoundingClientRect() : wr;
      innerChecks.chartWell = { width: Math.round(wr.width), height: Math.round(wr.height), svgFitsHorizontally: Boolean(sr && sr.left >= wr.left - 1 && sr.right <= wr.right + 1), readoutFitsHorizontally: Boolean(rr && rr.left >= sh.left - 1 && rr.right <= sh.right + 1) };
    }
    const op = root.querySelector('.hg-official-normal-pill');
    if (op && isBoxRendered(op)) {
      const pr = op.getBoundingClientRect(), pMid = pr.top + pr.height / 2;
      const dot = op.querySelector('.hg-official-dot'), lbl = op.querySelector('.hg-official-normal-label'), btn = op.querySelector('.hg-official-count-btn');
      const deltas = [dot, lbl, btn].filter((n) => n && isBoxRendered(n)).map((n) => { const nr = n.getBoundingClientRect(); return Math.abs((nr.top + nr.height / 2) - pMid); });
      const bCs = btn ? getComputedStyle(btn) : null;
      const bRect = btn && isBoxRendered(btn) ? btn.getBoundingClientRect() : null;
      innerChecks.officialPillAlignment = {
        symmetricPadding: bCs ? Math.abs(parseFloat(bCs.paddingTop || '0') - parseFloat(bCs.paddingBottom || '0')) <= 0.1 : false,
        maxDeltaY: deltas.length ? Number(Math.max(...deltas).toFixed(2)) : 0,
        countBtnWidth: bRect ? Number(bRect.width.toFixed(2)) : 0,
        countBtnHeight: bRect ? Number(bRect.height.toFixed(2)) : 0,
      };
    }
    const strips = [...root.querySelectorAll('.hg-status-strip')].filter((el) => isBoxRendered(el));
    if (strips.length > 0) {
      let maxRowDelta = 0;
      for (const st of strips) {
        const kids = [...st.children].filter((el) => isBoxRendered(el)).map((el) => el.getBoundingClientRect());
        const rows = [];
        for (const r of kids) { const row = rows.find((grp) => Math.abs(grp[0].top - r.top) < 12); if (row) row.push(r); else rows.push([r]); }
        for (const grp of rows) {
          if (grp.length < 2) continue;
          const mids = grp.map((r) => r.top + r.height / 2);
          maxRowDelta = Math.max(maxRowDelta, Math.max(...mids) - Math.min(...mids));
        }
      }
      innerChecks.statusStripAlignment = { stripCount: strips.length, maxRowCenterDeltaY: Number(maxRowDelta.toFixed(2)) };
    }
    const pWraps = [...root.querySelectorAll('.hg-dm-panel-title-wrap')].filter((el) => isBoxRendered(el));
    if (pWraps.length > 0) {
      let count = 0, maxIconDelta = 0;
      for (const w of pWraps) {
        const ic = w.querySelector('.hg-dm-section-icon'), txt = ic && ic.nextElementSibling;
        if (ic && txt && isBoxRendered(ic) && isBoxRendered(txt)) {
          const ir = ic.getBoundingClientRect(), tr = txt.getBoundingClientRect();
          count += 1; maxIconDelta = Math.max(maxIconDelta, Math.abs((ir.top + ir.height / 2) - (tr.top + tr.height / 2)));
        }
      }
      if (count > 0) innerChecks.panelHeadAlignment = { count, maxIconTitleDeltaY: Number(maxIconDelta.toFixed(2)) };
    }
    const uBox = root.querySelector('.hg-ups-countdown-box'), uBody = root.querySelector('.hg-ups-body'), uStat = root.querySelector('.hg-ups-status-col'), uCtrl = root.querySelector('.hg-ups-control-col');
    if (uBox && uBody && uStat && uCtrl && isBoxRendered(uBox) && isBoxRendered(uBody) && isBoxRendered(uStat) && isBoxRendered(uCtrl)) {
      const br = uBox.getBoundingClientRect(), byr = uBody.getBoundingClientRect(), sr = uStat.getBoundingClientRect(), cr = uCtrl.getBoundingClientRect();
      const desktopViewport = window.innerWidth > 960;
      innerChecks.upsCountdownLayout = { countdownBelowBody: br.top >= byr.bottom - 1, countdownFullWidth: Math.abs(br.width - byr.width) <= 2, controlNotStretched: !desktopViewport || (cr.height <= sr.height + 4 && br.top >= cr.bottom - 1), desktopViewport };
    }
    const bz = root.querySelector('.hg-brand-zone');
    if (bz && isBoxRendered(bz)) {
      const img = bz.querySelector('img.hg-brand-logo');
      const span = bz.querySelector('span.hg-brand-logo');
      const title = bz.querySelector('.hg-brand-title');
      const ir = img && isBoxRendered(img) ? img.getBoundingClientRect() : null;
      const tr = title && isBoxRendered(title) ? title.getBoundingClientRect() : null;
      let srcPath = '';
      if (img && img.src) {
        try { srcPath = new URL(img.src, window.location.href).pathname; } catch { srcPath = img.getAttribute('src') || ''; }
      }
      innerChecks.brandLogo = {
        isImg: Boolean(img),
        hasSpanLogo: Boolean(span),
        loaded: Boolean(img && img.complete && img.naturalWidth > 0 && img.naturalHeight > 0),
        width: ir ? Number(ir.width.toFixed(2)) : 0,
        height: ir ? Number(ir.height.toFixed(2)) : 0,
        centerDeltaY: ir && tr ? Number(Math.abs((ir.top + ir.height / 2) - (tr.top + tr.height / 2)).toFixed(2)) : 999,
        srcPath,
      };
    }
    const authCard = root.querySelector('.hg-lan-auth-card');
    if (authCard && isBoxRendered(authCard)) {
      const ar = authCard.getBoundingClientRect();
      innerChecks.lanAuthCard = { width: Number(ar.width.toFixed(2)) };
    }
    const nad = root.querySelector('.hg-nvr-dates-rail button[aria-pressed="true"]');
    if (nad && isVisible(nad)) {
      const nr = nad.getBoundingClientRect();
      const nbg = effectiveBg(nad), nfg = blend(parseRgba(getComputedStyle(nad).color), nbg);
      innerChecks.nvrActiveDate = {
        visible: true,
        width: Number(nr.width.toFixed(1)),
        height: Number(nr.height.toFixed(1)),
        ratio: Number(contrastRatio(nfg, nbg).toFixed(2)),
      };
    }
  }
  return { htmlLang: document.documentElement.lang, innerWidth: window.innerWidth, scrollWidth: document.documentElement.scrollWidth, horizontalOverflowPx: Math.max(0, document.documentElement.scrollWidth - window.innerWidth), unlabeledControls, clippedButtons, contrastWarnings, innerChecks };
})()
"""


PLUGIN_BRAND_SCREENS = (
    "03_pc_app_shadow_dm_normal_light",
    "05_pc_app_inline_dockerctl_light",
    "07_mobile_app_390_dm_ups_dark",
    "09_desktop_chromium_docker_light",
    "10_desktop_chromium_webdav_nested_modal_light",
    "11_desktop_chromium_download_dark",
    "12_desktop_chromium_cloudsync_qr_dark",
    "14_mobile_chromium_pcbackup_guidance_light",
)


def _brand_logo_error(label: str, logo: Any, expected_suffix: str = "/icon.svg") -> str | None:
    if not isinstance(logo, dict):
        return f"{label}: missing brandLogo probe"
    if not logo.get("isImg") or logo.get("hasSpanLogo") or not logo.get("loaded"):
        return f"{label}: invalid brandLogo image state ({logo})"
    w, h, dy = logo.get("width"), logo.get("height"), logo.get("centerDeltaY")
    src_path = str(logo.get("srcPath") or "")
    if (
        not isinstance(w, (int, float))
        or not isinstance(h, (int, float))
        or not isinstance(dy, (int, float))
        or float(w) < 27.0
        or abs(float(w) - float(h)) > 1.0
        or float(dy) > 2.5
        or not src_path.endswith(expected_suffix)
    ):
        return f"{label}: invalid brandLogo geometry/src ({logo})"
    return None


def validate_expected_inner_checks(captures: list[dict[str, Any]]) -> list[str]:
    by_name = {str(c.get("name") or ""): c for c in captures if isinstance(c, dict)}
    failures: list[str] = []

    def get_inner(screen: str) -> dict[str, Any] | None:
        cap = by_name.get(screen)
        if not isinstance(cap, dict):
            failures.append(f"{screen}: capture missing"); return None
        inner = cap.get("audit", {}).get("innerChecks") if isinstance(cap.get("audit"), dict) else None
        if not isinstance(inner, dict):
            failures.append(f"{screen}: innerChecks missing"); return None
        return inner

    if (s_in := get_inner("01_pc_app_hub_light")) is not None:
        sc = s_in.get("searchClearInside")
        if not isinstance(sc, dict):
            failures.append("01_pc_app_hub_light: missing searchClearInside probe")
        elif not sc.get("withinHorizontalBounds") or not sc.get("withinVerticalBounds") or float(sc.get("centerDeltaY", 999)) > 4.0:
            failures.append(f"01_pc_app_hub_light: invalid searchClearInside ({sc})")

    for hub_screen in ("01_pc_app_hub_light", "01a_pc_app_hub_official_alert_light", "06_mobile_app_360_hub_light"):
        if (hi := get_inner(hub_screen)) is None:
            continue
        op = hi.get("officialPillAlignment")
        if not isinstance(op, dict):
            failures.append(f"{hub_screen}: missing officialPillAlignment probe")
        elif (
            not op.get("symmetricPadding")
            or float(op.get("maxDeltaY", 999)) > 2.0
            or float(op.get("countBtnWidth", 0)) < 24.0
            or float(op.get("countBtnHeight", 0)) < 24.0
        ):
            failures.append(f"{hub_screen}: invalid officialPillAlignment ({op})")

    for dm in ("03_pc_app_shadow_dm_normal_light", "04_pc_app_shadow_dm_ups_emergency_dark", "04a_pc_app_shadow_dm_high_usage_light", "07_mobile_app_390_dm_ups_dark"):
        if (di := get_inner(dm)) is None:
            continue
        ups, cw = di.get("upsToggle"), di.get("chartWell")
        if not isinstance(ups, dict) or float(ups.get("trackWidth", 0)) <= 0 or float(ups.get("trackHeight", 0)) <= 0 or not ups.get("thumbFitsTrack"):
            failures.append(f"{dm}: invalid upsToggle ({ups})")
        if not isinstance(cw, dict) or int(cw.get("width", 0)) <= 0 or int(cw.get("height", 0)) <= 0 or not cw.get("svgFitsHorizontally") or not cw.get("readoutFitsHorizontally"):
            failures.append(f"{dm}: invalid chartWell ({cw})")
        sa = di.get("statusStripAlignment")
        if not isinstance(sa, dict) or int(sa.get("stripCount", 0)) <= 0 or float(sa.get("maxRowCenterDeltaY", 999)) > 1.5:
            failures.append(f"{dm}: invalid statusStripAlignment ({sa})")
        pa = di.get("panelHeadAlignment")
        if not isinstance(pa, dict) or int(pa.get("count", 0)) <= 0 or float(pa.get("maxIconTitleDeltaY", 999)) > 2.5:
            failures.append(f"{dm}: invalid panelHeadAlignment ({pa})")

    for ups_dm in ("04_pc_app_shadow_dm_ups_emergency_dark", "07_mobile_app_390_dm_ups_dark"):
        if (ui := get_inner(ups_dm)) is None:
            continue
        ul = ui.get("upsCountdownLayout")
        if not isinstance(ul, dict) or not ul.get("countdownBelowBody") or not ul.get("countdownFullWidth") or not ul.get("controlNotStretched"):
            failures.append(f"{ups_dm}: invalid upsCountdownLayout ({ul})")

    if (qi := get_inner("12_desktop_chromium_cloudsync_qr_dark")) is not None:
        if qi.get("qrFrameBg") != "rgb(255, 255, 255)":
            failures.append(f"12_desktop_chromium_cloudsync_qr_dark: expected qrFrameBg rgb(255, 255, 255), got {qi.get('qrFrameBg')!r}")

    for screen in ("05_pc_app_inline_dockerctl_light", "09_desktop_chromium_docker_light"):
        if (ai := get_inner(screen)) is not None:
            pc = ai.get("restartPickerContrast")
            if not isinstance(pc, dict) or not pc.get("raised") or not pc.get("hasSubtleBorder") or not pc.get("hasElevation"):
                failures.append(f"{screen}: recessed restart picker must have raised fill with subtle border and elevation ({pc})")

    if (wi := get_inner("13_mobile_chromium_wheel_picker_light")) is not None:
        w = wi.get("wheelLensAlignment")
        if not isinstance(w, dict):
            failures.append("13_mobile_chromium_wheel_picker_light: missing wheelLensAlignment probe")
        else:
            dy = w.get("deltaY")
            if int(w.get("rowCount", 0)) < 1 or float(w.get("lensHeight", 0)) <= 0 or float(w.get("itemHeight", 0)) <= 0 or not w.get("lensInsideViewport"):
                failures.append(f"13_mobile_chromium_wheel_picker_light: invalid wheel geometry ({w})")
            elif not isinstance(dy, (int, float)) or float(dy) > 2.0:
                failures.append(f"13_mobile_chromium_wheel_picker_light: wheel deltaY {dy!r} > 2.0px ({w})")

    for plugin_screen in PLUGIN_BRAND_SCREENS:
        if (pi := get_inner(plugin_screen)) is None:
            continue
        if (logo_err := _brand_logo_error(plugin_screen, pi.get("brandLogo"), "/icon.svg")) is not None:
            failures.append(logo_err)

    for auth_screen in ("08_desktop_chromium_lan_login_light", "08a_desktop_chromium_lan_reset_light"):
        if (ai := get_inner(auth_screen)) is None:
            continue
        card = ai.get("lanAuthCard")
        cw_val = card.get("width") if isinstance(card, dict) else None
        if not isinstance(cw_val, (int, float)) or abs(float(cw_val) - 440.0) > 1.0:
            failures.append(f"{auth_screen}: invalid lanAuthCard ({card})")
    for nvr_screen in ("15a_desktop_chromium_nvr_playback_dark", "16a_mobile_chromium_nvr_playback_light"):
        if (ni := get_inner(nvr_screen)) is None:
            continue
        nad = ni.get("nvrActiveDate")
        ratio = nad.get("ratio") if isinstance(nad, dict) else None
        if (
            not isinstance(nad, dict)
            or not nad.get("visible")
            or float(nad.get("width", 0)) <= 0
            or float(nad.get("height", 0)) <= 0
            or not isinstance(ratio, (int, float))
            or float(ratio) < 4.5
        ):
            failures.append(f"{nvr_screen}: invalid nvrActiveDate ({nad})")
    return failures


def verify_lan_diagnostics_zip(cdp: CDPClient, origin: str, directory: Path, wait_u) -> None:
    # The signed-in page can authenticate with its session header even when a
    # separate download request cannot use its cookie. Validate the saved ZIP.
    cookie = next(c for c in cdp.call("Network.getCookies", {"urls": [origin]})["cookies"]
                  if c["name"] == COOKIE_NAME)
    directory.mkdir()
    cdp.call("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(directory)})
    try:
        cdp.call("Network.deleteCookies", {"name": COOKIE_NAME, "url": origin})
        wait_u("Boolean(document.querySelector('[data-testid=hg-diagnostics-download-btn]:not(:disabled)'))")
        cdp.eval_js("document.querySelector('[data-testid=hg-diagnostics-download-btn]').click()")
        deadline = time.monotonic() + 10
        while not (archive := next(directory.glob("*.zip"), None)) and time.monotonic() < deadline:
            time.sleep(0.02)
        if archive is None:
            raise AssertionError("LAN diagnostics did not save a ZIP")
        with zipfile.ZipFile(archive) as zf:
            report = json.loads(zf.read("diagnostics.json"))
            assert report["scope"]["kind"] == "overview"
            assert archive.stem == Path(build_diagnostics_filename(report["generatedAt"])).stem
            assert zf.read("diagnostics.txt").decode("utf-8").strip()
    finally:
        cdp.call("Network.setCookie", {"url": origin, "name": cookie["name"], "value": cookie["value"],
            **{k: cookie[k] for k in ("path", "secure", "httpOnly", "sameSite", "expires") if k in cookie}})
        cdp.call("Browser.setDownloadBehavior", {"behavior": "default"})


def verify_update_check_focus(cdp: CDPClient, wait_u, press) -> None:
    """Hold only the check response, so focus during and after a real keyboard action is observable."""
    trigger = "document.getElementById('hg-uc-menu-btn-hub')"
    section = "document.querySelector('[data-testid=hg-uc-uptodate-section] button')"
    cdp.eval_js("document.getElementById('updateCenterBtn').click()")
    wait_u(f"Boolean({trigger} || {section})")
    if not cdp.eval_js(f"Boolean({trigger})"):
        cdp.eval_js(f"{section}.click()")
    wait_u(f"Boolean({trigger})")
    cdp.eval_js("""(() => {
        const original = window.fetch;
        window.fetch = (url, init) => {
            if (!String(url).endsWith('/api/updates/check')) return original(url, init);
            // Return the local fixture's existing snapshot, without checking external sources.
            window.fetch = original;
            return new Promise(resolve => {
                window.releaseSingleCheck = () => resolve(original(String(url).slice(0, -6), {
                    credentials: 'same-origin', headers: init.headers,
                }));
            });
        };
    })()""")
    cdp.eval_js(f"{trigger}.focus()")
    press("Enter", 13)
    wait_u("document.activeElement?.getAttribute('role') === 'menuitem' && document.activeElement.textContent.includes('检查更新')")
    press("Enter", 13)
    wait_u(f"{trigger}?.getAttribute('aria-disabled') === 'true' && document.activeElement === {trigger}")
    press("Enter", 13)
    wait_u(f"{trigger}?.getAttribute('aria-expanded') === 'false'")
    cdp.eval_js("window.releaseSingleCheck(); delete window.releaseSingleCheck")
    wait_u(f"{trigger}?.getAttribute('aria-disabled') !== 'true' && document.activeElement === {trigger}")
    cdp.eval_js("document.querySelector('button[aria-label=关闭更新中心]').click()")


STRICT_FLAG_KEYS: tuple[str, ...] = (
    "iframeSingleTopbarVerified",
    "iframeWorkbenchReturnClosed",
    "nestedEscapeSingleLayerDismissal",
    "hubMoreMenuVerified",
    "desktopMicroAppScrollVerified",
    "chartPopoverVerified",
    "modalBlurAndZeroJitterVerified",
    "folderBrowserHierarchyVerified",
    "downloadNatCheckboxVerified",
    "pcbackupCompanionAndPairingVerified",
    "glassButtonsVerified",
    "springSliderVerified",
    "officialMonitorVerified",
    "semanticCapacityCopyVerified",
    "noWaitingRateCopyVerified",
    "dockerVolumesNetworksVerified",
    "webdavEditConnVerified",
    "webdavAutoCompletionVerified",
    "webdavConfirmDeleteVerified",
    "downloadErrorStateVerified",
    "nvrWorkbenchVerified",
    "pluginBrandIconsVerified",
    "lanAuthCardWidthVerified",
    "sliderNoOverflowVerified",
    "pluginInfoStorageVerified",
    "pinnedIndicatorAndToastVerified",
    "mobileDockerImagesWrapVerified",
    "mobileDownloadWrapVerified",
    "mobileModalToastAvoidanceVerified",
    "mobilePickerFullscreenVerified",
)


def _has_strict_failure(summary: dict[str, Any]) -> bool:
    captures = summary.get("captures") or []
    return bool(
        not all(summary.get(flag) for flag in STRICT_FLAG_KEYS)
        or summary.get("consoleErrors")
        or summary.get("pageErrors")
        or summary.get("innerCheckFailures")
        or any(
            int(c["audit"].get("horizontalOverflowPx", 0)) > 0
            or c["audit"].get("unlabeledControls")
            or c["audit"].get("clippedButtons")
            or c["audit"].get("contrastWarnings")
            for c in captures
        )
    )


def _capture_diagnostic_screenshot_if_needed(
    cdp: Any,
    output_dir: Path,
    summary: dict[str, Any],
    *,
    capture_screenshots: bool,
) -> Path | None:
    if capture_screenshots or not _has_strict_failure(summary):
        return None
    if any(c.get("screenshot") for c in summary.get("captures") or []):
        return None
    diag_path = output_dir / "failure_strict.png"
    try:
        cdp.screenshot(diag_path, full_page=False)
        summary["failureScreenshot"] = str(diag_path)
        return diag_path
    except Exception:
        return None


class _WalkthroughSession(BrowserWalkthroughSession):
    """Walkthrough-specific fixture handles layered on top of generic browser session helpers."""

    def __init__(
        self,
        *,
        cdp: CDPClient,
        gw_port: int,
        lan_port: int,
        fixture_origin: str,
        output_dir: Path,
        capture_screenshots: bool,
        root: Path,
        installer: HubInstaller,
        dm_b: Any,
        finish_pull: threading.Event,
        cache_attached: threading.Event,
        finish_webdav_copy: threading.Event,
        qb_driver: Any,
        active_task: dict[str, Any],
        gw_115: Any,
        nvr_sandbox: DataPoolSandbox,
        nvr_engine: Any,
        password: str,
    ) -> None:
        super().__init__(
            cdp=cdp,
            output_dir=output_dir,
            capture_screenshots=capture_screenshots,
            audit_probe_js=AUDIT_PROBE_JS,
            inner_check_validator=validate_expected_inner_checks,
        )
        self.gw_port = gw_port
        self.lan_port = lan_port
        self.fixture_origin = fixture_origin
        self.root = root
        self.installer = installer
        self.dm_b = dm_b
        self.finish_pull = finish_pull
        self.cache_attached = cache_attached
        self.finish_webdav_copy = finish_webdav_copy
        self.qb_driver = qb_driver
        self.active_task = active_task
        self.gw_115 = gw_115
        self.nvr_sandbox = nvr_sandbox
        self.nvr_engine = nvr_engine
        self.password = password

    def app_url(self, pid: str) -> str:
        return f"http://127.0.0.1:{self.gw_port}/plugin/10001/pluginhub/apps/{pid}/index.html"
