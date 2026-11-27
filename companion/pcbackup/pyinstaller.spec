# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir spec producing dual GUI + CLI launchers sharing one _internal directory."""

from __future__ import annotations

import os

SPEC_DIR = os.path.abspath(SPECPATH)
REPO_ROOT = os.path.abspath(os.path.join(SPEC_DIR, "..", ".."))
ICON_ENV = os.environ.get("PCBACKUP_ICON_PATH", "").strip()
ICON_FILE = ICON_ENV if (ICON_ENV and os.path.isfile(ICON_ENV)) else None

COMMON_HIDDEN_IMPORTS = [
    "companion",
    "companion.pcbackup",
    "companion.pcbackup.cli",
    "companion.pcbackup.gui",
    "companion.pcbackup.tray",
    "pystray",
    "pystray._win32",
    "PIL",
    "PIL.Image",
    "PIL.ImageDraw",
    "PIL.ImageTk",
    "tkinter",
    "tkinter.ttk",
    "tkinter.filedialog",
    "tkinter.messagebox",
    "tkinter.scrolledtext",
]

COMMON_EXCLUDES = [
    "hub",
    "tests",
    "scripts",
    "adapters",
    "frontend",
    "pytest",
    "pip",
    "setuptools",
    "pkg_resources",
]

gui_a = Analysis(
    [os.path.join(SPEC_DIR, "gui_entry.py")],
    pathex=[REPO_ROOT],
    binaries=[],
    datas=[],
    hiddenimports=COMMON_HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=COMMON_EXCLUDES,
    noarchive=False,
    optimize=0,
)
gui_pyz = PYZ(gui_a.pure)
gui_exe = EXE(
    gui_pyz,
    gui_a.scripts,
    [],
    exclude_binaries=True,
    name="xiaomi-pcbackup-companion",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON_FILE,
)

cli_a = Analysis(
    [os.path.join(SPEC_DIR, "cli_entry.py")],
    pathex=[REPO_ROOT],
    binaries=[],
    datas=[],
    hiddenimports=COMMON_HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=COMMON_EXCLUDES,
    noarchive=False,
    optimize=0,
)
cli_pyz = PYZ(cli_a.pure)
cli_exe = EXE(
    cli_pyz,
    cli_a.scripts,
    [],
    exclude_binaries=True,
    name="xiaomi-pcbackup-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON_FILE,
)

coll = COLLECT(
    gui_exe,
    gui_a.binaries,
    gui_a.datas,
    cli_exe,
    cli_a.binaries,
    cli_a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="xiaomi-pcbackup-companion",
)
