"""Opt-in HKCU Windows Run-key autostart management (current user only, no UAC)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from . import APP_KEY

RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


def build_autostart_command() -> str:
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable)
        if executable.name.lower() == "xiaomi-pcbackup-cli.exe":
            executable = executable.with_name("xiaomi-pcbackup-companion.exe")
        return f'"{executable}"'
    return f'"{sys.executable}" -m companion.pcbackup gui'


def is_autostart_supported() -> bool:
    return os.name == "nt"


def get_autostart_status() -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False, "enabled": False, "command": ""}
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_KEY)
            return {"supported": True, "enabled": bool(val), "command": str(val or "")}
    except FileNotFoundError:
        return {"supported": True, "enabled": False, "command": ""}
    except OSError:
        return {"supported": True, "enabled": False, "command": ""}


def set_autostart(enabled: bool) -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False, "enabled": False, "command": ""}
    import winreg

    if enabled:
        cmd = build_autostart_command()
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, APP_KEY, 0, winreg.REG_SZ, cmd)
        return {"supported": True, "enabled": True, "command": cmd}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, APP_KEY)
    except FileNotFoundError:
        pass
    return {"supported": True, "enabled": False, "command": ""}
