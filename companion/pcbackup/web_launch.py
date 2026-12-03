"""Register the portable GUI as the current user's Windows URL handler."""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

from . import APP_DISPLAY_NAME

SCHEME = "xmhub-pcbackup"
OPEN_URI = f"{SCHEME}://open"


def register_web_launch() -> str:
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return "使用 Windows 便携版即可从网页打开伴侣。"
    if sys.argv[1:2] == ["--open-uri"]:
        # An activation already came through the handler. Only direct starts register its path.
        return "已通过网页打开伴侣。"

    import winreg

    executable = Path(sys.executable)
    if executable.name.lower() == "xiaomi-pcbackup-cli.exe":
        executable = executable.with_name("xiaomi-pcbackup-companion.exe")
    if not executable.is_file():
        return "找不到图形版程序，请解压完整便携包后重试。"

    base = rf"Software\Classes\{SCHEME}"
    values = (
        (base, "", f"URL:{APP_DISPLAY_NAME}"),
        (base + r"\DefaultIcon", "", f'"{executable}",0'),
        (base + r"\shell\open\command", "", f'"{executable}" --open-uri "%1"'),
        (base, "URL Protocol", ""),
    )
    changed = False
    try:
        for path, name, value in values:
            access = winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0, access) as key:
                try:
                    current = winreg.QueryValueEx(key, name)
                except FileNotFoundError:
                    current = None
                if current != (value, winreg.REG_SZ):
                    winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
                    changed = True
        if changed:
            # SHCNE_ASSOCCHANGED invalidates Explorer's cached protocol association.
            ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)
    except OSError as exc:
        return f"注册失败。请重开伴侣重试（Windows 错误 {exc.winerror}）。"
    return "已启用，可从 PC 备份网页打开此伴侣。"
