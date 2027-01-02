"""Generic browser interaction, accessibility, and screenshot helpers for UI smoke runs."""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import time
from typing import Any

from scripts.chromium_cdp import CDPClient


class BrowserWalkthroughSession:
    """Reusable CDP browser interaction, animation/theme control, and audit capture session."""

    def __init__(
        self,
        *,
        cdp: CDPClient,
        output_dir: Path,
        capture_screenshots: bool,
        audit_probe_js: str,
        inner_check_validator: Callable[[list[dict[str, Any]]], list[str]],
    ) -> None:
        self.cdp = cdp
        self.output_dir = output_dir
        self.capture_screenshots = capture_screenshots
        self._audit_probe_js = audit_probe_js
        self._inner_check_validator = inner_check_validator
        self.cur_w = 1280
        self.captures: list[dict[str, Any]] = []
        self.checked_menu_keys: set[str] = set()

    def set_env(self, w: int, h: int, dpr: float, mob: bool, theme: str) -> None:
        self.cur_w = w
        self.cdp.set_device_metrics(w, h, dpr=dpr, mobile=mob, color_scheme=theme)

    def wait_u(self, pred: str, sec: float = 12.0) -> bool:
        return self.cdp.wait_until(
            pred,
            timeout=sec,
            poll_interval=0.02,
            description=f"Walkthrough timed out waiting for: {pred}",
        )

    def wait_animations(self, selector: str | None = None, *, in_shadow: bool = False, timeout: float = 1.0) -> None:
        self.cdp.eval_js("new Promise(resolve => requestAnimationFrame(() => resolve(true)))")
        root_expr = "document.getElementById('managedPluginView')?.shadowRoot" if in_shadow else "document"
        if selector is None:
            pred = """(() => {
                const roots = [document, document.getElementById('managedPluginView')?.shadowRoot].filter(Boolean);
                const isFiniteRunning = (a) => a.playState === 'running' && Number.isFinite(a.effect?.getTiming?.().iterations ?? 1);
                return roots.every(r => typeof r.getAnimations !== 'function' || !r.getAnimations().some(isFiniteRunning));
            })()"""
        else:
            pred = f"""(() => {{
                const el = ({root_expr})?.querySelector({json.dumps(selector)});
                if (!el || typeof el.getAnimations !== 'function') return true;
                return !el.getAnimations().some(a => a.playState === 'running' && Number.isFinite(a.effect?.getTiming?.().iterations ?? 1));
            }})()"""
        dl = time.monotonic() + timeout
        while time.monotonic() < dl:
            if self.cdp.eval_js(pred):
                return
            time.sleep(0.02)

    def set_theme(self, t: str) -> None:
        changed = self.cdp.eval_js(f"""(() => {{
            const mode = {json.dumps(t)};
            const host = document.getElementById('managedPluginView');
            const shell = host?.shadowRoot?.querySelector('.dm-shell');
            const targets = [document.documentElement, host, shell].filter(Boolean);
            const changed = targets.some(el => el.getAttribute('data-theme') !== mode);
            try {{ localStorage.setItem('xiaomi_nas_ui_theme', mode); }} catch {{}}
            targets.forEach(el => el.setAttribute('data-theme', mode));
            window.dispatchEvent(new CustomEvent('hg-theme-change', {{detail: {{mode}}}}));
            return changed;
        }})()""")
        if changed:
            self.wait_animations(timeout=1.0)

    def nav(self, url: str, sel: str = ".hg-topbar") -> None:
        self.cdp.call("Page.navigate", {"url": url})
        self.wait_u(
            f"location.href === {json.dumps(url)} && document.readyState === 'complete' "
            f"&& Boolean(document.querySelector({json.dumps(sel)}))"
        )

    def press(self, key: str, virtual: int | None = None) -> None:
        self.cdp.press_key(key, virtual_key_code=virtual)

    def esc(self) -> None:
        self.cdp.press_key("Escape")
        self.cdp.eval_js("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))")

    def check_menu_keys(self, trigger_id: str, change_view: Callable[[], None] | None = None) -> None:
        if trigger_id in self.checked_menu_keys:
            return
        trigger = f"document.getElementById({json.dumps(trigger_id)})"
        self.cdp.eval_js(f"{trigger}.focus()")

        def focused_edge(edge: str) -> str:
            return f"""(() => {{
                const menu = {trigger}?.parentElement?.querySelector('[role="menu"]');
                const items = [...(menu?.querySelectorAll('button[role^=menuitem]:not([disabled])') || [])];
                const item = items[{edge}], rect = item?.getBoundingClientRect();
                const hit = rect && document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
                const bounds = menu?.getBoundingClientRect();
                return !!item && items.every(el => el.tabIndex === -1)
                    && document.activeElement === item && item.contains(hit)
                    && rect.top >= Math.max(0, bounds.top) - 1
                    && rect.bottom <= Math.min(innerHeight, bounds.bottom) + 1;
            }})()"""

        self.press("Enter", 13)
        self.wait_u(focused_edge("0"), 4.0)
        self.press("End", 35)
        self.wait_u(focused_edge("items.length - 1"), 4.0)
        if change_view:
            change_view()  # keep the open menu and its focused item
            self.wait_u(focused_edge("items.length - 1"), 4.0)
        self.press("ArrowDown", 40)
        self.wait_u(focused_edge("0"), 4.0)
        self.press("ArrowUp", 38)
        self.wait_u(focused_edge("items.length - 1"), 4.0)
        self.press("Escape", 27)
        self.wait_u(f"{trigger}.getAttribute('aria-expanded') === 'false' && document.activeElement === {trigger}", 4.0)
        self.checked_menu_keys.add(trigger_id)

    @staticmethod
    def _element_clickable_js(element_id: str) -> str:
        return f"""(() => {{
            const el = document.getElementById({json.dumps(element_id)});
            if (!el || !el.isConnected || el.hidden || el.disabled) return false;
            if (el.getAttribute('aria-disabled') === 'true') return false;
            if (typeof el.matches === 'function' && el.matches(':disabled')) return false;
            const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
            if (style && (style.display === 'none' || style.visibility === 'hidden' || style.pointerEvents === 'none')) return false;
            const rect = typeof el.getBoundingClientRect === 'function' ? el.getBoundingClientRect() : null;
            return el.getClientRects().length > 0 && (!rect || (rect.width > 0 && rect.height > 0));
        }})()"""

    def choose_menu_item(self, trigger_id: str, item_id: str) -> None:
        self.check_menu_keys(trigger_id)
        trigger = f"document.getElementById({json.dumps(trigger_id)})"
        self.wait_u(self._element_clickable_js(trigger_id))
        self.cdp.eval_js(f"{trigger}.click()")
        item = f"document.getElementById({json.dumps(item_id)})"
        self.wait_u(self._element_clickable_js(item_id))
        self.cdp.eval_js(f"{item}.click()")

    def picker_fills_viewport(self, test_id: str) -> bool:
        backdrop_sel = json.dumps(f'[data-testid="{test_id}-sheet-backdrop"]')
        sheet_sel = json.dumps(f'[data-testid="{test_id}-sheet"]')
        self.wait_u(f"""(() => {{
            const backdrop = document.querySelector({backdrop_sel});
            const sheet = document.querySelector({sheet_sel});
            if (!backdrop || !sheet) return false;
            const settled = (el) => typeof el.getAnimations !== 'function' || el.getAnimations().every((a) => a.playState !== 'running');
            const br = backdrop.getBoundingClientRect(), sr = sheet.getBoundingClientRect();
            return settled(backdrop) && settled(sheet) && Math.abs(sr.bottom - br.bottom) <= 1;
        }})()""", 5.0)
        return bool(self.cdp.eval_js(f"""(() => {{
            const el = document.querySelector({backdrop_sel});
            if (!el || el.closest('.hg-dm-panel')) return false;
            const r = el.getBoundingClientRect();
            return Math.abs(r.left) <= 1 && Math.abs(r.top) <= 1
                && Math.abs(r.width - innerWidth) <= 1 && Math.abs(r.height - innerHeight) <= 1;
        }})()"""))

    def wait_for_market_icons(self) -> None:
        self.wait_u("""(() => {
            const hubIcon = document.querySelector('img.hg-brand-logo');
            const cards = [...document.querySelectorAll('#pluginGrid [data-plugin-id]')];
            return hubIcon?.complete && hubIcon.naturalWidth === 256 && hubIcon.naturalHeight === 256
                && cards.length === 9 && cards.every(card => {
                const img = card.querySelector('.hg-plugin-icon-img');
                return img?.complete && img.naturalWidth > 0 && img.naturalWidth === img.naturalHeight
                    && new URL(img.src).pathname.endsWith('/icons/' + card.dataset.pluginId + '.png');
            });
        })()""")

    def wait_for_brand_logo(self, in_shadow: bool = False, expected_suffix: str = "/icon.svg") -> None:
        root_expr = "document.getElementById('managedPluginView')?.shadowRoot" if in_shadow else "document"
        self.wait_u(f"""(() => {{
            const r = {root_expr};
            const img = r?.querySelector('img.hg-brand-logo');
            if (!img || !img.complete || img.naturalWidth <= 0 || img.naturalHeight <= 0) return false;
            return new URL(img.src, window.location.href).pathname.endsWith({json.dumps(expected_suffix)});
        }})()""")

    def _probe_has_violation(self, entry: dict[str, Any]) -> bool:
        audit = entry["audit"]
        if (
            int(audit.get("horizontalOverflowPx", 0)) > 0
            or audit.get("unlabeledControls")
            or audit.get("clippedButtons")
            or audit.get("contrastWarnings")
        ):
            return True
        screen_prefix = f"{entry['name']}:"
        return any(err.startswith(screen_prefix) for err in self._inner_check_validator([entry]))

    def snap(self, name: str, env_id: str, full: bool = False) -> None:
        pr = self.cdp.eval_js(self._audit_probe_js)
        pr["requestedWidth"] = self.cur_w
        pr["horizontalOverflowPx"] = max(int(pr["horizontalOverflowPx"]), max(0, int(pr["innerWidth"]) - self.cur_w))
        entry: dict[str, Any] = {"name": name, "environment": env_id, "screenshot": None, "audit": pr}
        if self.capture_screenshots or self._probe_has_violation(entry):
            p = self.output_dir / f"{name}.png"
            self.cdp.screenshot(p, full_page=full)
            entry["screenshot"] = str(p)
        self.captures.append(entry)
