"""Native Tkinter/ttk 4-panel GUI for Xiaomi NAS PC Backup Windows Companion."""

from __future__ import annotations

import ctypes
import json
import os
import queue
import subprocess
import threading
import time
import webbrowser
from pathlib import Path, PureWindowsPath
from typing import Any

import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk

from . import APP_DISPLAY_NAME, __version__
from .config import DEFAULT_TEMP_EXCLUDE_PATTERNS
from .engine import CompanionController
from .logging_utils import redact_sensitive_text
from .paths import LocalPathSecurityError
from .single_instance import SingleInstanceGuard
from .tray import TrayController
from .web_launch import register_web_launch


PAGE = "#F3F6F3"
SURFACE = "#FFFFFF"
INK = "#172E28"
MUTED = "#50675E"
LINE = "#D3DFD8"
GREEN = "#11694F"
SIDEBAR = "#183B32"
MINT = "#C6EDD1"

PHASE_LABELS = {
    "queued": "等待中", "scanning": "扫描中", "planning": "比对文件",
    "transferring": "传输中", "confirming": "等待确认", "resuming": "断点续传",
    "retrying": "正在重试", "paused": "已暂停", "failed": "失败",
    "completed": "已完成", "completed_with_warnings": "完成，有提醒",
}


def _enable_windows_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
            if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
    except Exception:
        pass
    try:
        shcore = ctypes.windll.shcore  # type: ignore[attr-defined]
        shcore.SetProcessDpiAwareness(1)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
    except Exception:
        pass


def _format_ts(ts: int | None) -> str:
    if not ts:
        return "-"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))
    except Exception:
        return str(ts)


def _open_local_folder_in_explorer(path: str) -> None:
    target = Path(path)
    if not target.exists():
        return
    if os.name == "nt":
        os.startfile(str(target))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class CompanionAppWindow:
    """4-panel Tkinter GUI bound to a CompanionController and TrayController."""

    def __init__(
        self,
        *,
        controller: CompanionController,
        guard: SingleInstanceGuard,
        headless_smoke: bool = False,
    ) -> None:
        self.controller = controller
        self.guard = guard
        self.headless_smoke = headless_smoke
        self._event_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._closing = False
        self._snapshot: dict[str, Any] = controller.get_snapshot()
        self.activation_signals_received = 0

        self.root = tk.Tk()
        if headless_smoke:
            self.root.withdraw()
        self.root.title(f"{APP_DISPLAY_NAME} v{__version__}")
        self._scale = self.root.winfo_fpixels("1i") / 96
        width = min(self._px(1020), self.root.winfo_screenwidth() - self._px(20))
        height = min(self._px(688), self.root.winfo_screenheight() - self._px(72))
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(min(width, self._px(780)), min(height, self._px(548)))
        self._editing_pair = False
        self._shown_patterns: tuple[str, ...] | None = None
        self.web_launch_status = register_web_launch() if not headless_smoke else "测试模式"

        self._configure_styles()

        self.tray = TrayController(
            on_show=lambda: self.root.after(0, self.show_window),
            on_sync_now=self._trigger_all_sync,
            on_toggle_pause=self._toggle_global_pause_from_tray,
            on_quit=lambda: self.root.after(0, self.shutdown_completely),
            get_nas_url=lambda: self._snapshot.get("nasUrl") or "",
            logger=self.controller.logger,
        )
        if not headless_smoke:
            self.tray.start(self._snapshot)
            try:
                from PIL import ImageTk  # type: ignore[import-not-found]
                from .tray import create_companion_icon_image

                self._win_icon_photo = ImageTk.PhotoImage(create_companion_icon_image("connected", 64))
                self.root.iconphoto(True, self._win_icon_photo)
            except Exception:
                self._win_icon_photo = None

        self._build_widgets()
        self.controller.add_listener(self._on_controller_snapshot)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close_requested)
        self._apply_snapshot(self._snapshot)

    def _px(self, value: int) -> int:
        return round(value * self._scale)

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        family = "Microsoft YaHei UI" if os.name == "nt" else tkfont.nametofont("TkDefaultFont").actual("family")
        self.font_family = family
        style.configure(".", font=(family, 10), background=SURFACE, foreground=INK)
        style.configure("Page.TFrame", background=PAGE)
        style.configure("TFrame", background=SURFACE)
        style.configure("Card.TFrame", borderwidth=1, relief="solid", bordercolor=LINE, background=SURFACE)
        style.configure("TLabel", background=SURFACE, foreground=INK)
        style.configure("Title.TLabel", font=(family, 21, "bold"), background=PAGE)
        style.configure("Subtitle.TLabel", background=PAGE, foreground=MUTED)
        style.configure("Section.TLabel", font=(family, 12, "bold"))
        style.configure("Muted.TLabel", font=(family, 9), foreground=MUTED)
        style.configure("InlineError.TLabel", background="#FCE8DC", foreground="#843C19", padding=8)
        style.configure("TButton", width=0, padding=(self._px(12), self._px(6)), bordercolor=LINE,
                        background=SURFACE, lightcolor=SURFACE, darkcolor=SURFACE, focuscolor=GREEN)
        style.map("TButton", background=[("active", "#E9F2EB")], foreground=[("disabled", "#75867E")])
        style.configure("Primary.TButton", background=GREEN, foreground="white",
                        bordercolor=GREEN, lightcolor=GREEN, darkcolor=GREEN, focuscolor=MINT)
        style.map("Primary.TButton", background=[("disabled", "#E1E7E2"), ("active", "#0C543E")],
                  foreground=[("disabled", "#65796C")])
        style.configure("TEntry", padding=(7, 6), bordercolor=LINE, fieldbackground=SURFACE)
        style.map("TEntry", bordercolor=[("focus", GREEN)])
        style.configure("TCheckbutton", background=SURFACE, focuscolor=GREEN)
        style.map("TCheckbutton", background=[("active", SURFACE)])
        style.configure("Treeview", rowheight=self._px(34), background=SURFACE, fieldbackground=SURFACE,
                        borderwidth=0, foreground=INK)
        style.configure("Treeview.Heading", relief="flat", background="#EDF3EE", foreground=MUTED,
                        font=(family, 9, "bold"), padding=(6, 7))
        style.map("Treeview", background=[("selected", "#CEE8D5")], foreground=[("selected", INK)])
        style.configure("TSeparator", background=LINE)
        style.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": True, "sticky": "nswe"})]})])
        style.configure("Vertical.TScrollbar", width=self._px(8), background="#BCCDC1",
                        troughcolor="#F3F6F3", bordercolor=LINE, arrowcolor=MUTED, relief="flat")
        style.configure("Horizontal.TProgressbar", troughcolor="#E2ECE5", background=GREEN,
                        borderwidth=0, lightcolor=GREEN, darkcolor=GREEN)

    def _card(self, parent: tk.Misc, padding: int = 16) -> ttk.Frame:
        return ttk.Frame(parent, style="Card.TFrame", padding=self._px(padding))

    def _nav_icons(self, glyph: str) -> tuple[Any, Any]:
        """Use the Windows navigation glyphs at the current monitor's scale."""
        if os.name != "nt":
            return "", ""
        try:
            from PIL import Image, ImageDraw, ImageFont, ImageTk
            font = ImageFont.truetype("segmdl2.ttf", self._px(16))
        except (ImportError, OSError):
            return "", ""
        icons = []
        for color in ("#CEE5D7", SIDEBAR):
            icon = Image.new("RGBA", (self._px(29), self._px(23)))
            ImageDraw.Draw(icon).text((self._px(9), self._px(11)), glyph, font=font, fill=color, anchor="mm")
            icons.append(ImageTk.PhotoImage(icon, master=self.root))
        return icons[0], icons[1]

    @staticmethod
    def _wrapped(parent: tk.Misc, **options: Any) -> ttk.Label:
        label = ttk.Label(parent, anchor="w", justify="left", wraplength=400, **options)
        label.bind("<Configure>", lambda event: label.configure(wraplength=max(1, event.width - 2)))
        return label

    def _on_controller_snapshot(self, snap: dict[str, Any]) -> None:
        self._event_queue.put(snap)

    def _poll_loop(self) -> None:
        if self._closing:
            return
        latest: dict[str, Any] | None = None
        while True:
            try:
                latest = self._event_queue.get_nowait()
            except queue.Empty:
                break
        if latest is not None:
            self._snapshot = latest
            self._apply_snapshot(latest)
            self.tray.update_snapshot(latest)

        if self.guard.poll_activation_signal():
            self.activation_signals_received += 1
            if not self.headless_smoke:
                self.show_window()
        self.root.after(250, self._poll_loop)

    def _run_bg(self, label: str, fn: Any, on_success: Any = None) -> None:
        def _worker() -> None:
            try:
                res = fn()
                self.root.after(0, lambda: self._handle_bg_done(label, res, None, on_success))
            except Exception as exc:
                self.root.after(0, lambda err=exc: self._handle_bg_done(label, None, err, on_success))

        threading.Thread(target=_worker, name=f"pcbackup-ui-{label}", daemon=True).start()

    def _handle_bg_done(self, label: str, res: Any, err: Exception | None, on_success: Any) -> None:
        if self._closing:
            return
        if err is not None:
            msg = redact_sensitive_text(str(err))
            self.status_bar_var.set(f"{label}失败：{msg}")
            if not self.headless_smoke:
                messagebox.showerror(f"{label}失败", msg, parent=self.root)
            return
        self.status_bar_var.set(f"{label}完成")
        if on_success is not None:
            on_success(res)

    def _build_widgets(self) -> None:
        sidebar = tk.Frame(self.root, background=SIDEBAR, width=self._px(166))
        sidebar.pack(side=tk.LEFT, fill=tk.Y)
        sidebar.pack_propagate(False)
        tk.Label(sidebar, text="小米 NAS", bg=SIDEBAR, fg=MINT,
                 font=(self.font_family, 10, "bold")).pack(anchor="w", padx=self._px(19), pady=(27, 0))
        tk.Label(sidebar, text="备份伴侣", bg=SIDEBAR, fg="white",
                 font=(self.font_family, 19, "bold")).pack(anchor="w", padx=self._px(17), pady=(0, 23))

        main = ttk.Frame(self.root, style="Page.TFrame")
        main.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.status_bar_var = tk.StringVar(value="就绪")
        status = ttk.Frame(main, padding=(self._px(24), 5))
        status.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Label(status, textvariable=self.status_bar_var, style="Muted.TLabel").pack(anchor="w")
        ttk.Separator(main).pack(side=tk.BOTTOM, fill=tk.X)
        stack = ttk.Frame(main, style="Page.TFrame", padding=(self._px(24), self._px(16)))
        stack.pack(fill=tk.BOTH, expand=True)
        stack.columnconfigure(0, weight=1)
        stack.rowconfigure(0, weight=1)

        self.pages: dict[str, ttk.Frame] = {}
        self.nav_buttons: dict[str, tk.Button] = {}
        self.nav_icons = {}
        titles = ("NAS 连接", "备份目录", "备份任务", "设置与日志")
        for title, glyph in zip(titles, ("\uE839", "\uE8B7", "\uE895", "\uE713")):
            page = ttk.Frame(stack, style="Page.TFrame")
            self.pages[title] = page
            self.nav_icons[title] = self._nav_icons(glyph)
            button = tk.Button(sidebar, text=title, command=lambda name=title: self._show_page(name),
                               anchor="w", compound="left", font=(self.font_family, 11), relief="flat", borderwidth=0,
                               bg=SIDEBAR, fg="#E1EEE6", activebackground="#295345", activeforeground="white",
                               highlightbackground=SIDEBAR, highlightcolor=MINT, highlightthickness=1,
                               padx=self._px(14), pady=self._px(9), cursor="hand2")
            button.pack(fill=tk.X, padx=self._px(8), pady=2)
            self.nav_buttons[title] = button
        self.tab_connect, self.tab_sources, self.tab_jobs, self.tab_settings = self.pages.values()

        self.conn_badge_var = tk.StringVar()
        self.conn_badge_lbl = tk.Label(sidebar, bg=SIDEBAR, fg=MINT, anchor="w",
                                       textvariable=self.conn_badge_var, font=(self.font_family, 10, "bold"))
        self.conn_badge_lbl.pack(side=tk.BOTTOM, fill=tk.X, padx=self._px(18), pady=(0, 18))
        tk.Label(sidebar, bg=SIDEBAR, fg="#AFCCBD", text="连接状态",
                 font=(self.font_family, 9)).pack(side=tk.BOTTOM, anchor="w", padx=self._px(18))
        tk.Frame(sidebar, bg="#3E6053", height=1).pack(side=tk.BOTTOM, fill=tk.X, padx=self._px(18), pady=10)

        self._build_connect_tab()
        self._build_sources_tab()
        self._build_jobs_tab()
        self._build_settings_tab()
        self._show_page(titles[0])

    def _show_page(self, title: str) -> None:
        for name, page in self.pages.items():
            selected = name == title
            if selected:
                page.grid(row=0, column=0, sticky="nsew")
            else:
                page.grid_remove()
            self.nav_buttons[name].configure(bg=MINT if selected else SIDEBAR,
                                             fg=SIDEBAR if selected else "#E1EEE6",
                                             image=self.nav_icons[name][int(selected)])

    def _page_title(self, page: ttk.Frame, title: str, subtitle: str = "") -> None:
        ttk.Label(page, text=title, style="Title.TLabel").pack(anchor="w", pady=(0, 0 if subtitle else self._px(14)))
        if subtitle:
            self._wrapped(page, text=subtitle, style="Subtitle.TLabel").pack(fill=tk.X, pady=(2, self._px(14)))

    def _build_connect_tab(self) -> None:
        self._page_title(self.tab_connect, "NAS 连接")
        self.alert_var = tk.StringVar()
        self.alert_frame = self._wrapped(self.tab_connect, textvariable=self.alert_var, style="InlineError.TLabel")

        strip = tk.Frame(self.tab_connect, bg="#DBECDF")
        strip.pack(fill=tk.X, pady=(0, self._px(12)))
        # This diagram mirrors the state of the actual link, including an interrupted pairing.
        self.link_diagram = tk.Canvas(strip, width=self._px(120), height=self._px(60),
                                      bg="#DBECDF", borderwidth=0, highlightthickness=0)
        self.link_diagram.pack(side=tk.RIGHT, padx=self._px(14), pady=4)
        d = self.link_diagram
        p = self._px
        d.create_rectangle(p(4), p(15), p(37), p(36), outline=SIDEBAR, width=p(2))
        d.create_line(p(20), p(37), p(20), p(43), fill=SIDEBAR, width=p(2))
        d.create_line(p(11), p(44), p(30), p(44), fill=SIDEBAR, width=p(2))
        self.diagram_link = d.create_line(p(43), p(29), p(78), p(29), fill=GREEN, width=p(2), dash=(3, 3))
        d.create_rectangle(p(85), p(12), p(110), p(45), outline=SIDEBAR, width=p(2))
        for x in (91, 96):
            d.create_line(p(x), p(18), p(x), p(32), fill=SIDEBAR, width=p(2))
        d.create_oval(p(100), p(36), p(104), p(40), fill=GREEN, outline="")
        self.strip_title = tk.StringVar()
        self.strip_detail = tk.StringVar()
        tk.Label(strip, textvariable=self.strip_title, anchor="w", font=(self.font_family, 13, "bold"),
                 fg=SIDEBAR, bg="#DBECDF").pack(fill=tk.X, padx=p(15), pady=(9, 0))
        tk.Label(strip, textvariable=self.strip_detail, anchor="w", font=(self.font_family, 9),
                 fg="#385646", bg="#DBECDF").pack(fill=tk.X, padx=p(15), pady=(0, 9))

        self.connect_info_box = self._card(self.tab_connect)
        grid = self.connect_info_box
        grid.columnconfigure(1, weight=1)
        self.nas_url_var = tk.StringVar()
        self.cert_fp_var = tk.StringVar()
        self.tls_state_var = tk.StringVar()
        self.device_info_var = tk.StringVar()
        self.last_hb_var = tk.StringVar()
        ttk.Label(grid, text="连接详情", style="Section.TLabel").grid(row=0, column=0, columnspan=2,
                                                                    sticky="w", pady=(0, 9))
        for row, (label, var) in enumerate((
            ("NAS 地址", self.nas_url_var), ("本机设备", self.device_info_var), ("最近心跳", self.last_hb_var),
            ("TLS 校验", self.tls_state_var), ("证书 SHA-256", self.cert_fp_var),
        ), start=1):
            ttk.Label(grid, text=label, style="Muted.TLabel").grid(row=row, column=0, sticky="nw", pady=4, padx=(0, 14))
            self._wrapped(grid, textvariable=var).grid(row=row, column=1, sticky="ew", pady=4)
        controls = ttk.Frame(grid)
        controls.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(11, 0))
        ttk.Button(controls, text="刷新连接", style="Primary.TButton", command=self._on_refresh_nas).pack(side=tk.LEFT)
        ttk.Button(controls, text="打开 NAS 网页", command=self._on_open_hub_web).pack(side=tk.LEFT, padx=5)
        ttk.Button(controls, text="重新配对", command=lambda: self._edit_pairing(True)).pack(side=tk.LEFT)
        ttk.Button(controls, text="取消配对", command=self._on_unpair).pack(side=tk.RIGHT)

        self.pair_box = self._card(self.tab_connect)
        pair = self.pair_box
        ttk.Label(pair, text="配对这台电脑", style="Section.TLabel").pack(anchor="w")
        self._wrapped(pair, text="在 NAS 网页的「PC 增量备份」中生成配对串，然后粘贴到这里。",
                      style="Muted.TLabel").pack(fill=tk.X, pady=(2, 10))
        ttk.Label(pair, text="设备名称").pack(anchor="w")
        self.device_name_var = tk.StringVar(value=str(self._snapshot.get("deviceName") or "Windows-PC"))
        ttk.Entry(pair, textvariable=self.device_name_var).pack(fill=tk.X, pady=(3, 9))
        ttk.Label(pair, text="一次性配对串").pack(anchor="w")
        self.bundle_text = tk.Text(pair, height=3, wrap=tk.CHAR, font=(self.font_family, 10),
                                   foreground=INK, bg=SURFACE, relief="flat", borderwidth=0, padx=8, pady=6,
                                   highlightthickness=1, highlightbackground=LINE, highlightcolor=GREEN)
        self.bundle_text.pack(fill=tk.X, pady=(3, 4))
        ttk.Label(pair, text="配对串在 10 分钟内有效，限用一次。", style="Muted.TLabel").pack(anchor="w")
        actions = ttk.Frame(pair)
        actions.pack(fill=tk.X, pady=(12, 0))
        ttk.Button(actions, text="验证并连接", style="Primary.TButton", command=self._on_pair_submit).pack(side=tk.LEFT)
        self.cancel_edit = ttk.Button(actions, text="返回连接详情", command=lambda: self._edit_pairing(False))

    def _edit_pairing(self, editing: bool) -> None:
        self._editing_pair = editing
        self._display_connection(self._snapshot)

    def _display_connection(self, snap: dict[str, Any]) -> None:
        paired = bool(snap.get("deviceId") and snap.get("nasUrl"))
        editing = not paired or self._editing_pair
        self.connect_info_box.pack_forget()
        self.pair_box.pack_forget()
        self.alert_frame.pack_forget()
        if self.alert_var.get():
            self.alert_frame.pack(fill=tk.X, pady=(0, 8))
        (self.pair_box if editing else self.connect_info_box).pack(fill=tk.X)
        if paired and editing:
            self.cancel_edit.pack(side=tk.LEFT, padx=6)
        else:
            self.cancel_edit.pack_forget()

    def _table(self, parent: ttk.Frame, columns: list[tuple[str, str, int]], empty: str,
               *, height: int) -> tuple[ttk.Treeview, ttk.Label]:
        body = ttk.Frame(parent)
        body.pack(fill=tk.BOTH, expand=True)
        tree = ttk.Treeview(body, columns=[key for key, _, _ in columns], show="headings",
                            selectmode="browse", height=height)
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        tree.pack(fill=tk.BOTH, expand=True)
        for key, heading, width in columns:
            tree.heading(key, text=heading, anchor="w")
            tree.column(key, width=self._px(width), minwidth=self._px(55), anchor="w")
        return tree, ttk.Label(tree, text=empty, style="Muted.TLabel", anchor="center")

    def _build_sources_tab(self) -> None:
        self._page_title(self.tab_sources, "备份目录", "选择允许备份的本机文件夹。只有在这台电脑上授权的目录才能参与同步。")
        card = self._card(self.tab_sources)
        card.pack(fill=tk.BOTH, expand=True)
        toolbar = ttk.Frame(card)
        toolbar.pack(fill=tk.X, pady=(0, 12))
        ttk.Button(toolbar, text="添加目录", style="Primary.TButton", command=self._on_authorize_dir).pack(side=tk.LEFT)
        self.open_dir_button = ttk.Button(toolbar, text="打开文件夹", command=self._on_open_selected_dir)
        self.open_dir_button.pack(side=tk.LEFT, padx=6)
        self.revoke_dir_button = ttk.Button(toolbar, text="撤销授权", command=self._on_revoke_dir)
        self.revoke_dir_button.pack(side=tk.RIGHT)
        self.sources_tree, self.empty_sources = self._table(
            card, [("label", "目录名称", 140), ("rootPath", "本机路径", 275), ("status", "授权状态", 90)],
            "尚未添加备份目录", height=5)
        self.sources_tree.bind("<<TreeviewSelect>>", lambda _e: self._update_source_selection())
        self.source_detail_var = tk.StringVar()
        self._wrapped(card, textvariable=self.source_detail_var, style="Muted.TLabel").pack(fill=tk.X, pady=(8, 0))

    def _build_jobs_tab(self) -> None:
        self._page_title(self.tab_jobs, "备份任务")
        card = self._card(self.tab_jobs, 12)
        card.pack(fill=tk.BOTH, expand=True)
        toolbar = ttk.Frame(card)
        toolbar.pack(fill=tk.X, pady=(0, 8))
        self.global_pause_var = tk.BooleanVar()
        ttk.Checkbutton(toolbar, text="暂停本机全部任务", variable=self.global_pause_var,
                        command=self._on_toggle_global_pause_ui).pack(side=tk.LEFT)
        ttk.Button(toolbar, text="刷新任务", command=self._on_refresh_nas).pack(side=tk.RIGHT)
        self.jobs_tree, self.empty_jobs = self._table(
            card, [("source", "本机目录", 165), ("target", "NAS 目标", 185), ("phase", "状态", 115), ("percent", "进度", 65)],
            "尚无任务，请在 NAS 工作台创建备份任务", height=3)
        self.jobs_tree.bind("<<TreeviewSelect>>", lambda _e: self._render_selected_job_detail())

        actions = ttk.Frame(card)
        actions.pack(fill=tk.X, pady=(10, 0))
        self.sync_button = ttk.Button(actions, text="立即备份", style="Primary.TButton",
                                      command=lambda: self._on_job_sync(full_verify=False))
        self.verify_button = ttk.Button(actions, text="完整校验", command=lambda: self._on_job_sync(full_verify=True))
        self.pause_button = ttk.Button(actions, text="暂停任务", command=self._on_toggle_selected_job_pause)
        for button in (self.sync_button, self.verify_button, self.pause_button):
            button.pack(side=tk.LEFT, padx=(0, 6))

        detail = self._card(self.tab_jobs, 12)
        detail.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        ttk.Label(detail, text="执行详情", style="Section.TLabel").pack(anchor="w")
        self.job_detail_var = tk.StringVar()
        self._wrapped(detail, textvariable=self.job_detail_var).pack(fill=tk.X, pady=(2, 6))
        self.job_progress = ttk.Progressbar(detail, maximum=100, mode="determinate")
        self.job_progress.pack(fill=tk.X, pady=(0, 6))
        self.job_issues_text = self._text_viewer(detail, 2)

    def _text_viewer(self, parent: ttk.Frame, height: int) -> tk.Text:
        frame = ttk.Frame(parent)
        frame.pack(fill=tk.BOTH, expand=True)
        view = tk.Text(frame, height=height, state=tk.DISABLED, wrap=tk.WORD, font=(self.font_family, 9),
                       foreground=INK, bg="#F4F7F4", relief="flat", borderwidth=0, padx=8, pady=6)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=view.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        view.configure(yscrollcommand=scroll.set)
        view.pack(fill=tk.BOTH, expand=True)
        return view

    def _build_settings_tab(self) -> None:
        self._page_title(self.tab_settings, "设置与日志")
        opts = self._card(self.tab_settings, 12)
        opts.pack(fill=tk.X)
        self.autostart_var = tk.BooleanVar()
        self.autostart_cb = ttk.Checkbutton(opts, text="登录 Windows 后自动启动伴侣", variable=self.autostart_var,
                                            command=self._on_toggle_autostart)
        self.autostart_cb.pack(anchor="w")
        self.autostart_note_var = tk.StringVar()
        self._wrapped(opts, textvariable=self.autostart_note_var, style="Muted.TLabel").pack(fill=tk.X, pady=(2, 6))
        launch = ttk.Frame(opts)
        launch.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(launch, text="网页唤起").pack(side=tk.LEFT, anchor="n", padx=(0, 10))
        self._wrapped(launch, text=self.web_launch_status, style="Muted.TLabel").pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._wrapped(opts, text=str(self.controller.paths.data_dir), style="Muted.TLabel").pack(
            side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(opts, text="打开数据目录", command=lambda: _open_local_folder_in_explorer(
            str(self.controller.paths.data_dir))).pack(side=tk.RIGHT)

        filters = self._card(self.tab_settings, 12)
        filters.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(filters, text="过滤规则", style="Section.TLabel").pack(anchor="w")
        self._wrapped(
            filters,
            text="用逗号分隔规则：无尾斜杠仅匹配文件（如 *.tmp、logs/*.log），以 / 结尾（如 cache/、logs/cache/）排除目录及其子树。普通隐藏文件默认备份，.del 文件始终跳过。",
            style="Muted.TLabel",
        ).pack(fill=tk.X, pady=(1, 5))
        row = ttk.Frame(filters)
        row.pack(fill=tk.X)
        self.filter_patterns_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.filter_patterns_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(row, text="保存", command=self._on_save_filters).pack(side=tk.LEFT, padx=5)
        ttk.Button(row, text="恢复默认", command=self._on_reset_filters).pack(side=tk.LEFT)

        logs = self._card(self.tab_settings, 12)
        logs.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        toolbar = ttk.Frame(logs)
        toolbar.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(toolbar, text="运行日志", style="Section.TLabel").pack(side=tk.LEFT)
        ttk.Button(toolbar, text="退出伴侣", command=self.shutdown_completely).pack(side=tk.RIGHT)
        ttk.Button(toolbar, text="刷新日志", command=self._refresh_log_viewer).pack(side=tk.RIGHT, padx=6)
        self.log_viewer = self._text_viewer(logs, 2)

    @staticmethod
    def _update_rows(tree: ttk.Treeview, empty: ttk.Label, rows: dict[str, tuple]) -> None:
        for row_id in tree.get_children():
            if row_id not in rows:
                tree.delete(row_id)
        for row_id, values in rows.items():
            if tree.exists(row_id):
                tree.item(row_id, values=values)
            else:
                tree.insert("", tk.END, iid=row_id, values=values)
        if rows:
            empty.place_forget()
        else:
            empty.place(relx=0.5, rely=0.6, anchor="center")

    def _update_source_selection(self) -> None:
        selection = self.sources_tree.selection()
        src = next((s for s in self._snapshot.get("authorizedSources", []) if s["sourceId"] in selection), None)
        self.open_dir_button.configure(state=tk.NORMAL if src and src["available"] else tk.DISABLED)
        self.revoke_dir_button.configure(state=tk.NORMAL if src and not src["revoked"] else tk.DISABLED)
        self.source_detail_var.set(f"{src['rootPath']}  ·  {src['sourceId']}" if src else "")

    def _apply_snapshot(self, snap: dict[str, Any]) -> None:
        self._snapshot = snap
        conn = str(snap.get("connectionState") or "unpaired")
        states = {
            "unpaired": "未配对", "ready": "等待心跳", "connected": "已连接",
            "offline": "NAS 离线", "tls_mismatch": "证书指纹变化", "revoked": "授权已撤销", "error": "连接异常",
        }
        badge = states.get(conn, conn)
        self.conn_badge_var.set(f"●  {badge}")
        self.conn_badge_lbl.configure(fg="#F4C4AB" if conn in ("tls_mismatch", "revoked", "error", "offline") else MINT)
        self.link_diagram.itemconfigure(self.diagram_link, dash=() if conn == "connected" else (3, 3))
        dev_name = str(snap.get("deviceName") or "此电脑")
        self.strip_title.set(dev_name)
        self.strip_detail.set(snap.get("nasUrl") or "尚未绑定 NAS")
        self.nas_url_var.set(snap.get("nasUrl") or "—")
        self.cert_fp_var.set(str(snap.get("certSha256") or "—"))
        self.tls_state_var.set(str(snap.get("tlsStatus") or "—"))
        self.device_info_var.set(f"{dev_name}  ·  {snap['deviceId']}" if snap.get("deviceId") else dev_name)
        self.last_hb_var.set(_format_ts(snap.get("lastHeartbeatAt")))
        if conn in ("tls_mismatch", "revoked"):
            message = "设备授权已撤销，请生成新的配对串。" if conn == "revoked" else (
                "证书指纹变化，连接已停止。确认 NAS 更换证书后，在网页撤销旧设备并重新配对。")
            detail = redact_sensitive_text(str(snap.get("lastError") or ""))
            self.alert_var.set(f"{message}\n{detail}" if detail else message)
        else:
            self.alert_var.set("")
        self._display_connection(snap)

        sources = {}
        for src in snap.get("authorizedSources") or []:
            status = "已撤销" if src.get("revoked") else ("已授权" if src.get("available") else "路径不可用")
            sources[src["sourceId"]] = (src.get("label", ""), src.get("rootPath", ""), status)
        self._update_rows(self.sources_tree, self.empty_sources, sources)
        self._update_source_selection()

        self.global_pause_var.set(bool(snap.get("globalLocalPaused")))
        paused = set(snap.get("localPausedJobs") or [])
        jobs = {}
        for job in snap.get("jobs") or []:
            jid = str(job["id"])
            phase = str(job.get("phase") or job.get("status") or "queued")
            state = PHASE_LABELS.get(phase, phase)
            if jid in paused or snap.get("globalLocalPaused"):
                state = "本机已暂停"
            elif job.get("status") == "paused":
                state = "NAS 已暂停"
            jobs[jid] = (job.get("sourcePath", ""), job.get("nasTargetPath", ""), state,
                         f"{job.get('percent', 0)}%")
        self._update_rows(self.jobs_tree, self.empty_jobs, jobs)
        self._render_selected_job_detail()

        auto = snap.get("autostart") or {}
        self.autostart_cb.configure(state=tk.NORMAL if auto.get("supported") else tk.DISABLED)
        self.autostart_var.set(bool(auto.get("supported") and auto.get("enabled")))
        self.autostart_note_var.set("仅对当前 Windows 用户生效。" if auto.get("supported") else "当前环境不支持 Windows 自启动。")

        patterns = tuple(snap.get("filterPatterns") or [])
        if patterns != self._shown_patterns:
            self.filter_patterns_var.set(", ".join(patterns))
            self._shown_patterns = patterns
        self._refresh_log_viewer()

    def _render_selected_job_detail(self) -> None:
        sel = self.jobs_tree.selection()
        jid = sel[0] if sel else None
        job = next((j for j in (self._snapshot.get("jobs") or []) if j.get("id") == jid), None)
        for button in (self.sync_button, self.verify_button, self.pause_button):
            button.configure(state=tk.NORMAL if job else tk.DISABLED)
        self.pause_button.configure(text="恢复任务" if jid in (self._snapshot.get("localPausedJobs") or []) else "暂停任务")
        self.job_progress.configure(value=(job.get("percent") or 0) if job else 0)
        if job is None:
            runs = self._snapshot.get("recentRuns") or []
            if runs:
                latest = runs[0]
                self.job_detail_var.set(
                    f"最近执行 · {PHASE_LABELS.get(latest.get('phase'), latest.get('phase'))}，"
                    f"新增/更新 {latest.get('backedUp', 0)}，未变 {latest.get('unchanged', 0)}，"
                    f"跳过 {latest.get('skipped', 0)}，失败 {latest.get('failed', 0)}"
                )
            else:
                self.job_detail_var.set("选择任务后可查看传输进度和跳过的文件。")
            self._set_readonly_text(self.job_issues_text, "")
            return

        source = PureWindowsPath(job.get("sourcePath") or "")
        summary = f"{source.name or source.anchor or '所选目录'}  ·  {job.get('transferredBytesText') or '0 B / 0 B'}"
        rep = job.get("reportSummary") if isinstance(job.get("reportSummary"), dict) else None
        if rep:
            self.job_detail_var.set(
                f"{summary}\n"
                f"新增/更新 {rep.get('backedUp', 0)} · 未变 {rep.get('unchanged', 0)} · "
                f"过滤 {rep.get('filtered', 0)} · 跳过 {rep.get('skipped', 0)} · 失败 {rep.get('failed', 0)}"
            )
            issues = rep.get("issues") or []
            lines = [f"[{it.get('kind')}] {it.get('path')} -> {it.get('reason')}" for it in issues]
            self._set_readonly_text(self.job_issues_text, "\n".join(lines) if lines else "暂无跳过或失败条目。")
        else:
            self.job_detail_var.set(summary)
            self._set_readonly_text(self.job_issues_text, job.get("lastSyncAt") or "")

    @staticmethod
    def _set_readonly_text(widget: tk.Text, content: str) -> None:
        if widget.get("1.0", "end-1c") == content:
            return
        widget.configure(state=tk.NORMAL)
        widget.delete("1.0", tk.END)
        if content:
            widget.insert("1.0", content)
        widget.configure(state=tk.DISABLED)

    def _refresh_log_viewer(self) -> None:
        lines = self.controller.get_recent_logs(max_lines=150)
        self._set_readonly_text(self.log_viewer, "\n".join(lines))

    def _on_pair_submit(self) -> None:
        raw = self.bundle_text.get("1.0", tk.END).strip()
        if not raw:
            messagebox.showwarning("缺少配对串", "请先粘贴来自 Hub Web 的 XMHUB-PAIR-V1:... 配对串。", parent=self.root)
            return
        dev_name = self.device_name_var.get().strip() or None
        self.status_bar_var.set("正在校验 TLS 证书指纹并交换一次性配对凭据…")

        def _after(_res: Any) -> None:
            self.bundle_text.delete("1.0", tk.END)
            self._edit_pairing(False)
            messagebox.showinfo("配对成功", "已完成 TLS 证书指纹固定并配对小米 NAS。", parent=self.root)

        self._run_bg(
            "配对 NAS",
            lambda: self.controller.pair_with_bundle(raw, device_name=dev_name),
            on_success=_after,
        )

    def _on_refresh_nas(self) -> None:
        self.status_bar_var.set("正在向 NAS 发送心跳并拉取最新任务…")
        self._run_bg("刷新状态", self.controller.refresh_from_nas)

    def _on_open_hub_web(self) -> None:
        url = (self._snapshot.get("nasUrl") or "").strip()
        if url.startswith("https://"):
            webbrowser.open(url)
        else:
            messagebox.showinfo("尚未绑定 NAS", "请先完成 NAS 配对。", parent=self.root)

    def _on_unpair(self) -> None:
        if not messagebox.askyesno(
            "取消配对确认",
            "取消配对将清除本机存储的伴侣令牌，但不会删除 NAS 上已备份的历史文件。是否继续？",
            parent=self.root,
        ):
            return
        self.controller.unpair()
        self.status_bar_var.set("已取消配对并清除本机凭据")

    def _on_authorize_dir(self) -> None:
        chosen = filedialog.askdirectory(title="选择允许小米 NAS 备份的本机文件夹", mustexist=True, parent=self.root)
        if not chosen:
            return
        if not messagebox.askyesno(
            "确认目录授权",
            f"确定允许同步此本机目录及其子文件（单向备份到 NAS，不上传符号链接/重解析点）？\n\n{chosen}",
            parent=self.root,
        ):
            return
        try:
            src = self.controller.authorize_directory(chosen)
            self.status_bar_var.set(f"已授权本机目录：{src['rootPath']} ({src['sourceId']})")
        except LocalPathSecurityError as exc:
            messagebox.showerror("目录不可授权", exc.message, parent=self.root)

    def _on_revoke_dir(self) -> None:
        sel = self.sources_tree.selection()
        if not sel:
            messagebox.showinfo("请选择目录", "请先在列表中选择一个已授权目录。", parent=self.root)
            return
        sid = sel[0]
        if not messagebox.askyesno(
            "撤销目录授权",
            f"确定撤销目录 {sid} 的本机备份授权？撤销后将立即拒绝该目录的新同步，但 NAS 已有备份文件完整保留。",
            parent=self.root,
        ):
            return
        self.controller.revoke_directory(sid)
        self.status_bar_var.set(f"已撤销目录 {sid} 授权")

    def _on_open_selected_dir(self) -> None:
        sel = self.sources_tree.selection()
        if not sel:
            return
        sid = sel[0]
        src = next((s for s in (self._snapshot.get("authorizedSources") or []) if s.get("sourceId") == sid), None)
        if src and src.get("rootPath"):
            _open_local_folder_in_explorer(str(src["rootPath"]))

    def _on_toggle_global_pause_ui(self) -> None:
        paused = bool(self.global_pause_var.get())
        self.controller.set_global_paused(paused)
        self.status_bar_var.set("已启用本机全局暂停" if paused else "已恢复本机全局同步")

    def _toggle_global_pause_from_tray(self) -> None:
        cur = bool(self._snapshot.get("globalLocalPaused", False))
        self.controller.set_global_paused(not cur)

    def _trigger_all_sync(self) -> None:
        self.controller.trigger_sync(full_verify=False)

    def _on_job_sync(self, *, full_verify: bool) -> None:
        sel = self.jobs_tree.selection()
        jid = sel[0] if sel else None
        if not jid:
            messagebox.showinfo("请选择任务", "请先在任务列表中选择一个备份任务（或确保已同步过任务列表）。", parent=self.root)
            return
        self.status_bar_var.set("正在执行完整校验扫描…" if full_verify else "正在执行增量备份…")
        self._run_bg(
            "完整校验" if full_verify else "增量备份",
            lambda: self.controller.run_sync_cycle(target_job_id=jid, full_verify=full_verify, force=True),
        )

    def _on_toggle_selected_job_pause(self) -> None:
        sel = self.jobs_tree.selection()
        if not sel:
            messagebox.showinfo("请选择任务", "请先在列表中选择一个任务。", parent=self.root)
            return
        jid = sel[0]
        paused_set = set(self._snapshot.get("localPausedJobs") or [])
        next_paused = jid not in paused_set
        self.controller.set_local_paused(jid, next_paused)
        self.status_bar_var.set(f"已在本机{'暂停' if next_paused else '恢复'}任务 {jid}")

    def _on_toggle_autostart(self) -> None:
        desired = bool(self.autostart_var.get())
        self.controller.set_autostart(desired)
        self.status_bar_var.set("已开启开机自启" if desired else "已关闭开机自启")

    def _on_save_filters(self) -> None:
        pats = [p.strip() for p in self.filter_patterns_var.get().split(",") if p.strip()]
        self.controller.set_filter_patterns(pats)
        self.status_bar_var.set("已保存本机过滤规则")

    def _on_reset_filters(self) -> None:
        self.controller.set_filter_patterns(list(DEFAULT_TEMP_EXCLUDE_PATTERNS))
        self.filter_patterns_var.set(", ".join(DEFAULT_TEMP_EXCLUDE_PATTERNS))
        self.status_bar_var.set("已恢复默认过滤规则")

    def show_window(self) -> None:
        if self._closing:
            return
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except Exception:
            pass

    def _on_close_requested(self) -> None:
        if self.tray.available and not self.headless_smoke:
            self.root.withdraw()
            with self.controller.config_store.edit() as cfg:
                notify_first_close = not cfg.firstCloseNotified
                cfg.firstCloseNotified = True
            if notify_first_close:
                self.tray.notify(
                    APP_DISPLAY_NAME,
                    "已最小化到系统托盘并继续后台增量同步。如需彻底退出，请在托盘菜单选择「安全退出」。",
                )
            return
        self.shutdown_completely()

    def shutdown_completely(self) -> None:
        if self._closing:
            return
        self._closing = True
        self.controller.close()
        self.tray.stop()
        self.guard.release()
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self.controller.start_background()
        self.root.after(250, self._poll_loop)
        self.root.mainloop()


def launch_gui(controller: CompanionController) -> int:
    _enable_windows_dpi_awareness()
    guard = SingleInstanceGuard(controller.paths.lock_file)
    try:
        acquired = guard.acquire()
    except OSError as exc:
        controller.logger.error("Unable to acquire GUI instance lock (error %s)", exc.errno)
        controller.close()
        return 1
    if not acquired:
        controller.logger.info("Another GUI instance is already active; signaled existing window and exiting.")
        controller.close()
        return 0
    app = CompanionAppWindow(controller=controller, guard=guard, headless_smoke=False)
    try:
        app.run()
    finally:
        app.shutdown_completely()
    return 0


def run_gui_smoke(
    controller: CompanionController,
    *,
    hold_sec: float = 0.0,
    smoke_output: Path | None = None,
) -> dict[str, Any]:
    """Non-interactive Tkinter 4-panel smoke check suitable for headless or Windows CI EXE runs."""
    _enable_windows_dpi_awareness()
    guard = SingleInstanceGuard(controller.paths.lock_file)
    if not guard.acquire():
        report = {
            "ok": True,
            "alreadyRunning": True,
            "activatedExisting": True,
            "dataDir": str(controller.paths.data_dir),
        }
        if smoke_output is not None:
            smoke_output.parent.mkdir(parents=True, exist_ok=True)
            smoke_output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        controller.close()
        return report

    app = CompanionAppWindow(controller=controller, guard=guard, headless_smoke=True)
    try:
        tab_titles = list(app.pages)
        app.root.update_idletasks()
        app.root.update()
        deadline = time.monotonic() + max(0.0, float(hold_sec))
        while time.monotonic() < deadline:
            if guard.poll_activation_signal():
                app.activation_signals_received += 1
            app.root.update()
            time.sleep(0.05)
        if guard.poll_activation_signal():
            app.activation_signals_received += 1
        report = {
            "ok": len(tab_titles) == 4,
            "alreadyRunning": False,
            "tabsCount": len(tab_titles),
            "tabTitles": tab_titles,
            "trayAvailable": app.tray.available,
            "activationSignalsReceived": app.activation_signals_received,
            "connectionState": app._snapshot.get("connectionState"),
            "dataDir": str(controller.paths.data_dir),
        }
        if smoke_output is not None:
            smoke_output.parent.mkdir(parents=True, exist_ok=True)
            smoke_output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report
    finally:
        app.shutdown_completely()
