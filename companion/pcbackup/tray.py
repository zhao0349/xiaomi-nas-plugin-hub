"""Native system tray icon integration via pystray + Pillow with graceful headless fallback."""

from __future__ import annotations

import logging
import threading
import webbrowser
from typing import Any
from collections.abc import Callable

from . import APP_DISPLAY_NAME


def _resolve_visual_state(snapshot: dict[str, Any]) -> str:
    conn = str(snapshot.get("connectionState") or "unpaired")
    if conn in ("tls_mismatch", "revoked", "error"):
        return "warning"
    if snapshot.get("activeJobId"):
        return "syncing"
    if conn in ("connected", "ready"):
        return "connected"
    return "disconnected"


def create_companion_icon_image(state: str = "connected", size: int = 64) -> Any:
    """Render a crisp geometric tray/window badge using Pillow."""
    from PIL import Image, ImageDraw  # type: ignore[import-not-found]

    palette = {
        "connected": ("#10B981", "#047857", "#ECFDF5"),
        "syncing": ("#1664FF", "#1D4ED8", "#EFF6FF"),
        "warning": ("#EF4444", "#B91C1C", "#FEF2F2"),
        "disconnected": ("#64748B", "#475569", "#F1F5F9"),
    }
    fill_color, border_color, accent_color = palette.get(state, palette["disconnected"])
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = max(2, size // 16)
    radius = max(4, size // 5)
    draw.rounded_rectangle(
        [pad, pad, size - pad - 1, size - pad - 1],
        radius=radius,
        fill=fill_color,
        outline=border_color,
        width=max(2, size // 24),
    )
    # Upward sync glyph
    cx = size // 2
    arrow_w = size // 4
    shaft_w = max(2, size // 12)
    draw.polygon(
        [(cx, pad + size // 5), (cx - arrow_w, cx), (cx + arrow_w, cx)],
        fill=accent_color,
    )
    draw.rectangle(
        [cx - shaft_w, cx - 1, cx + shaft_w, size - pad - size // 4],
        fill=accent_color,
    )
    bar_h = max(2, size // 14)
    draw.rectangle(
        [pad + size // 5, size - pad - size // 5, size - pad - size // 5, size - pad - size // 5 + bar_h],
        fill=accent_color,
    )
    return img


class TrayController:
    """Daemon-thread pystray controller reflecting live sync & TLS state."""

    def __init__(
        self,
        *,
        on_show: Callable[[], None],
        on_sync_now: Callable[[], None],
        on_toggle_pause: Callable[[], None],
        on_quit: Callable[[], None],
        get_nas_url: Callable[[], str],
        logger: logging.Logger,
    ) -> None:
        self._on_show = on_show
        self._on_sync_now = on_sync_now
        self._on_toggle_pause = on_toggle_pause
        self._on_quit = on_quit
        self._get_nas_url = get_nas_url
        self._logger = logger

        self._icon: Any = None
        self._thread: threading.Thread | None = None
        self._state = "disconnected"
        self._global_paused = False
        self.available = False

    def start(self, initial_snapshot: dict[str, Any] | None = None) -> bool:
        try:
            import pystray  # type: ignore[import-not-found]
        except Exception as exc:
            self._logger.info("System tray library unavailable (%s); continuing without tray", exc)
            self.available = False
            return False

        snap = initial_snapshot or {}
        self._state = _resolve_visual_state(snap)
        self._global_paused = bool(snap.get("globalLocalPaused", False))

        try:
            image = create_companion_icon_image(self._state, 64)
            menu = pystray.Menu(
                pystray.MenuItem("显示主窗口", lambda _icon, _item: self._on_show(), default=True),
                pystray.MenuItem("打开 Hub Web 管理界面", lambda _icon, _item: self._open_hub_web()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("立即增量备份全部任务", lambda _icon, _item: self._on_sync_now()),
                pystray.MenuItem(
                    lambda _item: "恢复本机全部同步" if self._global_paused else "暂停本机全部同步",
                    lambda _icon, _item: self._on_toggle_pause(),
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("安全退出（保留断点）", lambda _icon, _item: self._on_quit()),
            )
            icon = pystray.Icon(
                "xiaomi-nas-pcbackup",
                image,
                APP_DISPLAY_NAME,
                menu=menu,
            )
        except Exception as exc:
            self._logger.warning("Failed to initialize pystray icon (%s); continuing without tray", exc)
            self.available = False
            return False

        self._icon = icon
        self.available = True
        self._thread = threading.Thread(
            target=self._run_icon_loop,
            name="pcbackup-tray",
            daemon=True,
        )
        self._thread.start()
        return True

    def _run_icon_loop(self) -> None:
        if self._icon is None:
            return
        try:
            self._icon.run()
        except Exception as exc:
            self._logger.warning("System tray loop exited unexpectedly: %s", exc)
            self.available = False

    def _open_hub_web(self) -> None:
        url = (self._get_nas_url() or "").strip()
        if url.startswith("https://"):
            try:
                webbrowser.open(url)
            except Exception as exc:
                self._logger.warning("Failed to open Hub Web URL: %s", exc)

    def notify(self, title: str, message: str) -> None:
        if not self.available or self._icon is None:
            return
        try:
            self._icon.notify(message, title)
        except Exception:
            pass

    def update_snapshot(self, snapshot: dict[str, Any]) -> None:
        if not self.available or self._icon is None:
            return
        next_state = _resolve_visual_state(snapshot)
        next_paused = bool(snapshot.get("globalLocalPaused", False))
        changed = (next_state != self._state) or (next_paused != self._global_paused)
        self._state = next_state
        self._global_paused = next_paused
        if not changed:
            return
        try:
            self._icon.icon = create_companion_icon_image(next_state, 64)
            state_labels = {
                "connected": "已连接",
                "syncing": "正在增量备份",
                "warning": "需要关注",
                "disconnected": "未连接",
            }
            self._icon.title = f"{APP_DISPLAY_NAME} - {state_labels.get(next_state, next_state)}"
            self._icon.update_menu()
        except Exception:
            pass

    def stop(self) -> None:
        icon = self._icon
        self._icon = None
        self.available = False
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
