"""Root-scoped DOM/ShadowRoot interaction helper for picker regression checks."""
from __future__ import annotations

import json

from scripts.chromium_cdp import CDPClient


class _PickerPage:
    """Root-scoped DOM/ShadowRoot interaction helper for a single fixture document."""

    def __init__(self, cdp: CDPClient, filename: str, fixture_url: str) -> None:
        self.cdp = cdp
        self.filename = filename
        self.fixture_url = fixture_url

    def set_viewport(self, width: int, height: int, *, mobile: bool, touch: bool | None = None) -> None:
        self.cdp.set_device_metrics(width, height, dpr=1, mobile=mobile, touch=touch)

    def navigate(self) -> None:
        self.cdp.call('Page.navigate', {'url': f'{self.fixture_url}/{self.filename}'})

    def js(self, expr: str):
        return self.cdp.eval_js(
            f"(() => {{const r=document.body?.shadowRoot || document;"
            f"const q=s=>r.querySelector(s);return ({expr});}})()"
        )

    def wait(self, expr: str, timeout_s: float = 5.0) -> None:
        self.cdp.wait_for_js(expr, timeout=timeout_s, label=self.filename)

    def select(self, selector: str) -> str:
        return f'q({json.dumps(selector)})'

    def focus(self, selector: str) -> None:
        self.js(f'{self.select(selector)}.focus()')
        self.wait(f'!!{self.select(selector)} && r.activeElement === {self.select(selector)}')

    def check_focus(self, selector: str) -> None:
        self.wait(f'!!{self.select(selector)} && r.activeElement === {self.select(selector)}')

    def ax_name(self, selector: str) -> str:
        res = self.cdp.call('Runtime.evaluate', {
            'expression': f"(document.body?.shadowRoot || document).querySelector({json.dumps(selector)})",
            'returnByValue': False,
        })
        object_id = (res.get('result') or {}).get('objectId')
        assert object_id, f'Element not found for AX name check: {selector}'
        try:
            tree = self.cdp.call('Accessibility.getPartialAXTree', {
                'objectId': object_id,
                'fetchRelatives': False,
            })
            nodes = tree.get('nodes') or []
            for node in nodes:
                if not node.get('ignored'):
                    return str((node.get('name') or {}).get('value') or '')
            raise AssertionError(f'No non-ignored AX node for {selector}: {nodes}')
        finally:
            self.cdp.call('Runtime.releaseObject', {'objectId': object_id})

    def click_tab(self, group: str, label: str) -> None:
        tabs = self.select(f'[role=tablist][aria-label="{group}"]')
        self.js(
            f'[...{tabs}.querySelectorAll("[role=tab]")].find(t=>'
            f't.querySelector(".hg-segmented-label").textContent.trim() === {json.dumps(label)}).click()'
        )

    def press(self, key: str, shift: bool = False) -> None:
        self.cdp.press_key(key, shift=shift)
