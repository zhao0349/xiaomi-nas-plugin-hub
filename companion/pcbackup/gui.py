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
from pathlib import Path
from typing import Any

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

from . import APP_DISPLAY_NAME, __version__
from .config import DEFAULT_TEMP_EXCLUDE_PATTERNS, PairingBundleError
from .engine import CompanionController
from .logging_utils import redact_sensitive_text
from .paths import LocalPathSecurityError
from .single_instance import SingleInstanceGuard
from .tls_client import NasApiError, RedirectDisallowedError, TlsPinMismatchError
from .tray import TrayController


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
        self.root.geometry("960x680")
        self.root.minsize(780, 560)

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

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        for theme in ("vista", "xpnative", "clam", "default"):
            if theme in style.theme_names():
                try:
                    style.theme_use(theme)
                    break
                except Exception:
                    pass
        font_family = "Microsoft YaHei UI" if os.name == "nt" else "TkDefaultFont"
        self.root.option_add("*Font", (font_family, 10))
        style.configure("Title.TLabel", font=(font_family, 12, "bold"))
        style.configure("Banner.TLabel", font=(font_family, 9))
        style.configure("Warn.TLabel", foreground="#B91C1C", font=(font_family, 10, "bold"))
        style.configure("Ok.TLabel", foreground="#047857", font=(font_family, 10, "bold"))
        style.configure("Muted.TLabel", foreground="#475569", font=(font_family, 9))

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
        root_frame = ttk.Frame(self.root, padding=12)
        root_frame.pack(fill=tk.BOTH, expand=True)

        header = ttk.Frame(root_frame)
        header.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(header, text=f"{APP_DISPLAY_NAME} (v{__version__})", style="Title.TLabel").pack(side=tk.LEFT)
        self.conn_badge_var = tk.StringVar(value="状态：未配对")
        self.conn_badge_lbl = ttk.Label(header, textvariable=self.conn_badge_var, style="Muted.TLabel")
        self.conn_badge_lbl.pack(side=tk.RIGHT)

        self.notebook = ttk.Notebook(root_frame)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        self.tab_connect = ttk.Frame(self.notebook, padding=12)
        self.tab_sources = ttk.Frame(self.notebook, padding=12)
        self.tab_jobs = ttk.Frame(self.notebook, padding=12)
        self.tab_settings = ttk.Frame(self.notebook, padding=12)

        self.notebook.add(self.tab_connect, text="1. 连接与配对")
        self.notebook.add(self.tab_sources, text="2. 本机已授权目录")
        self.notebook.add(self.tab_jobs, text="3. 备份任务与进度")
        self.notebook.add(self.tab_settings, text="4. 设置与日志")

        self._build_connect_tab()
        self._build_sources_tab()
        self._build_jobs_tab()
        self._build_settings_tab()

        footer = ttk.Frame(root_frame)
        footer.pack(fill=tk.X, pady=(8, 0))
        self.status_bar_var = tk.StringVar(value="就绪（仅出站 TLS 指纹固定连接，未开启任何本地监听端口）")
        ttk.Label(footer, textvariable=self.status_bar_var, style="Muted.TLabel").pack(side=tk.LEFT)

    def _build_connect_tab(self) -> None:
        self.alert_frame = ttk.LabelFrame(self.tab_connect, text="连接安全提醒", padding=10)
        self.alert_var = tk.StringVar(value="")
        ttk.Label(self.alert_frame, textvariable=self.alert_var, style="Warn.TLabel", wraplength=860).pack(
            anchor=tk.W, fill=tk.X
        )

        self.connect_info_box = ttk.LabelFrame(self.tab_connect, text="当前 NAS 绑定与 TLS 证书固定状态", padding=10)
        self.connect_info_box.pack(fill=tk.X, pady=(0, 10))
        grid = ttk.Frame(self.connect_info_box)
        grid.pack(fill=tk.X)

        self.nas_url_var = tk.StringVar(value="-")
        self.cert_fp_var = tk.StringVar(value="-")
        self.tls_state_var = tk.StringVar(value="-")
        self.device_info_var = tk.StringVar(value="-")
        self.last_hb_var = tk.StringVar(value="-")

        rows = [
            ("NAS HTTPS 地址：", self.nas_url_var),
            ("固定证书 SHA-256：", self.cert_fp_var),
            ("TLS 校验状态：", self.tls_state_var),
            ("设备 ID / 名称：", self.device_info_var),
            ("最近心跳时间：", self.last_hb_var),
        ]
        for idx, (label, var) in enumerate(rows):
            ttk.Label(grid, text=label).grid(row=idx, column=0, sticky=tk.W, pady=2, padx=(0, 8))
            ttk.Label(grid, textvariable=var).grid(row=idx, column=1, sticky=tk.W, pady=2)

        btn_row = ttk.Frame(self.connect_info_box)
        btn_row.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(btn_row, text="立即心跳检测 / 拉取任务", command=self._on_refresh_nas).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btn_row, text="在浏览器打开 Hub Web", command=self._on_open_hub_web).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btn_row, text="取消配对（清除本机凭据）", command=self._on_unpair).pack(side=tk.RIGHT)

        pair_box = ttk.LabelFrame(self.tab_connect, text="通过一次性配对串连接小米 NAS", padding=10)
        pair_box.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            pair_box,
            text="请在 Hub Web「PC 增量备份 → 生成配对串」获取 10 分钟有效的 XMHUB-PAIR-V1:... 配对串，粘贴到下方：",
            style="Banner.TLabel",
        ).pack(anchor=tk.W, pady=(0, 6))

        name_row = ttk.Frame(pair_box)
        name_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(name_row, text="本机设备显示名称：").pack(side=tk.LEFT, padx=(0, 8))
        self.device_name_var = tk.StringVar(value=str(self._snapshot.get("deviceName") or "Windows-PC"))
        ttk.Entry(name_row, textvariable=self.device_name_var, width=36).pack(side=tk.LEFT)

        self.bundle_text = tk.Text(pair_box, height=5, wrap=tk.WORD)
        self.bundle_text.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        pair_actions = ttk.Frame(pair_box)
        pair_actions.pack(fill=tk.X)
        ttk.Button(pair_actions, text="验证 TLS 指纹并配对连接", command=self._on_pair_submit).pack(side=tk.LEFT)

    def _build_sources_tab(self) -> None:
        ttk.Label(
            self.tab_sources,
            text="安全边界：仅你在本机主动选择并确认授权的目录允许被读取并参与备份；NAS 网页端无权下发或修改任何本地路径。",
            style="Banner.TLabel",
            wraplength=880,
        ).pack(anchor=tk.W, pady=(0, 8))

        toolbar = ttk.Frame(self.tab_sources)
        toolbar.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(toolbar, text="选择并授权本机目录…", command=self._on_authorize_dir).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(toolbar, text="撤销所选目录授权", command=self._on_revoke_dir).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(toolbar, text="在资源管理器打开", command=self._on_open_selected_dir).pack(side=tk.LEFT)

        cols = ("sourceId", "label", "rootPath", "status")
        self.sources_tree = ttk.Treeview(self.tab_sources, columns=cols, show="headings", height=12)
        self.sources_tree.heading("sourceId", text="目录标识 (sourceId)")
        self.sources_tree.heading("label", text="显示名称")
        self.sources_tree.heading("rootPath", text="本机绝对路径")
        self.sources_tree.heading("status", text="状态")
        self.sources_tree.column("sourceId", width=150, stretch=False)
        self.sources_tree.column("label", width=160, stretch=False)
        self.sources_tree.column("rootPath", width=440)
        self.sources_tree.column("status", width=120, stretch=False)
        self.sources_tree.pack(fill=tk.BOTH, expand=True)

    def _build_jobs_tab(self) -> None:
        top_bar = ttk.Frame(self.tab_jobs)
        top_bar.pack(fill=tk.X, pady=(0, 8))

        self.global_pause_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            top_bar,
            text="本机全局暂停所有同步任务（独立于 NAS 端状态，保留断点）",
            variable=self.global_pause_var,
            command=self._on_toggle_global_pause_ui,
        ).pack(side=tk.LEFT)
        ttk.Button(top_bar, text="刷新任务", command=self._on_refresh_nas).pack(side=tk.RIGHT)

        cols = ("id", "source", "target", "phase", "percent", "summary")
        self.jobs_tree = ttk.Treeview(self.tab_jobs, columns=cols, show="headings", height=8)
        self.jobs_tree.heading("id", text="任务 ID")
        self.jobs_tree.heading("source", text="本地源目录")
        self.jobs_tree.heading("target", text="NAS 目标目录")
        self.jobs_tree.heading("phase", text="状态")
        self.jobs_tree.heading("percent", text="进度")
        self.jobs_tree.heading("summary", text="最近摘要")
        self.jobs_tree.column("id", width=120, stretch=False)
        self.jobs_tree.column("source", width=180)
        self.jobs_tree.column("target", width=210)
        self.jobs_tree.column("phase", width=105, stretch=False)
        self.jobs_tree.column("percent", width=60, stretch=False)
        self.jobs_tree.column("summary", width=210)
        self.jobs_tree.pack(fill=tk.BOTH, expand=True)
        self.jobs_tree.bind("<<TreeviewSelect>>", lambda _e: self._render_selected_job_detail())

        act_bar = ttk.Frame(self.tab_jobs)
        act_bar.pack(fill=tk.X, pady=8)
        ttk.Button(act_bar, text="立即增量备份", command=lambda: self._on_job_sync(full_verify=False)).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(act_bar, text="完整校验扫描", command=lambda: self._on_job_sync(full_verify=True)).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(act_bar, text="本机暂停 / 恢复此任务", command=self._on_toggle_selected_job_pause).pack(
            side=tk.LEFT
        )

        detail_box = ttk.LabelFrame(self.tab_jobs, text="所选任务详情与跳过/失败明细", padding=8)
        detail_box.pack(fill=tk.BOTH, expand=True)
        self.job_detail_var = tk.StringVar(value="请选择上方一个备份任务查看详细进度与最近一次执行明细。")
        ttk.Label(detail_box, textvariable=self.job_detail_var, wraplength=880).pack(anchor=tk.W, pady=(0, 4))
        self.job_issues_text = scrolledtext.ScrolledText(detail_box, height=6, state=tk.DISABLED)
        self.job_issues_text.pack(fill=tk.BOTH, expand=True)

    def _build_settings_tab(self) -> None:
        opt_box = ttk.LabelFrame(self.tab_settings, text="运行与本机自启动设置", padding=10)
        opt_box.pack(fill=tk.X, pady=(0, 10))

        self.autostart_var = tk.BooleanVar(value=False)
        self.autostart_cb = ttk.Checkbutton(
            opt_box,
            text="开机自动启动系统托盘同步（仅写入当前用户 HKCU\\...\\Run，无需管理员权限）",
            variable=self.autostart_var,
            command=self._on_toggle_autostart,
        )
        self.autostart_cb.pack(anchor=tk.W)
        self.autostart_note_var = tk.StringVar(value="")
        ttk.Label(opt_box, textvariable=self.autostart_note_var, style="Muted.TLabel").pack(anchor=tk.W, pady=(2, 6))

        dir_row = ttk.Frame(opt_box)
        dir_row.pack(fill=tk.X)
        ttk.Label(dir_row, text=f"本机数据与缓存目录：{self.controller.paths.data_dir}", style="Muted.TLabel").pack(
            side=tk.LEFT
        )
        ttk.Button(
            dir_row,
            text="打开数据目录",
            command=lambda: _open_local_folder_in_explorer(str(self.controller.paths.data_dir)),
        ).pack(side=tk.RIGHT)

        filter_box = ttk.LabelFrame(self.tab_settings, text="临时文件过滤规则（逗号分隔）", padding=10)
        filter_box.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(
            filter_box,
            text="说明：普通隐藏点文件（如 .gitignore / .env.example）默认正常备份；以保留墓碑后缀 .del 结尾的文件会显式跳过并记录。",
            style="Banner.TLabel",
            wraplength=880,
        ).pack(anchor=tk.W, pady=(0, 6))
        frow = ttk.Frame(filter_box)
        frow.pack(fill=tk.X)
        self.filter_patterns_var = tk.StringVar(value=", ".join(DEFAULT_TEMP_EXCLUDE_PATTERNS))
        ttk.Entry(frow, textvariable=self.filter_patterns_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Button(frow, text="保存过滤规则", command=self._on_save_filters).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(frow, text="恢复默认", command=self._on_reset_filters).pack(side=tk.LEFT)

        log_box = ttk.LabelFrame(self.tab_settings, text="本机脱敏运行日志", padding=10)
        log_box.pack(fill=tk.BOTH, expand=True)
        lrow = ttk.Frame(log_box)
        lrow.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(lrow, text="刷新日志", command=self._refresh_log_viewer).pack(side=tk.LEFT)
        ttk.Button(lrow, text="安全退出（保留断点）", command=self.shutdown_completely).pack(side=tk.RIGHT)

        self.log_viewer = scrolledtext.ScrolledText(log_box, height=10, state=tk.DISABLED)
        self.log_viewer.pack(fill=tk.BOTH, expand=True)

    def _apply_snapshot(self, snap: dict[str, Any]) -> None:
        conn = str(snap.get("connectionState") or "unpaired")
        conn_map = {
            "unpaired": ("未配对", "Muted.TLabel"),
            "ready": ("已配置（待心跳确认）", "Muted.TLabel"),
            "connected": ("已连接 · TLS 指纹已固定", "Ok.TLabel"),
            "offline": ("NAS 离线或不可达", "Warn.TLabel"),
            "tls_mismatch": ("TLS 证书指纹变化（已阻断）", "Warn.TLabel"),
            "revoked": ("设备授权已被吊销", "Warn.TLabel"),
            "error": ("连接异常", "Warn.TLabel"),
        }
        badge_text, badge_style = conn_map.get(conn, (conn, "Muted.TLabel"))
        self.conn_badge_var.set(f"状态：{badge_text}")
        self.conn_badge_lbl.configure(style=badge_style)

        self.nas_url_var.set(snap.get("nasUrl") or "未绑定")
        fp = str(snap.get("certSha256") or "")
        self.cert_fp_var.set(fp if fp else "未固定")
        self.tls_state_var.set(str(snap.get("tlsStatus") or "-"))
        dev_id = str(snap.get("deviceId") or "")
        dev_name = str(snap.get("deviceName") or "")
        self.device_info_var.set(f"{dev_name} ({dev_id})" if dev_id else f"{dev_name} (未配对)")
        self.last_hb_var.set(_format_ts(snap.get("lastHeartbeatAt")))

        if conn in ("tls_mismatch", "revoked"):
            detail = snap.get("lastError") or badge_text
            hint = (
                "请从小米 NAS Hub Web 重新生成一次性配对串完成绑定。"
                if conn == "revoked"
                else "出于防中间人安全策略，伴侣端已阻断后续请求且未发送令牌；若你在 NAS 上主动更换了局域网证书，请在 Hub Web 中吊销旧设备并重新生成配对串完成绑定。"
            )
            self.alert_var.set(f"{detail}\n{hint}")
            if not self.alert_frame.winfo_ismapped():
                self.alert_frame.pack(fill=tk.X, pady=(0, 10), before=self.connect_info_box)
        elif self.alert_frame.winfo_ismapped():
            self.alert_frame.pack_forget()

        # Authorized sources table
        for item_id in self.sources_tree.get_children():
            self.sources_tree.delete(item_id)
        for src in snap.get("authorizedSources") or []:
            status_txt = "已撤销" if src.get("revoked") else ("正常可用" if src.get("available") else "路径暂不可用")
            self.sources_tree.insert(
                "",
                tk.END,
                iid=src["sourceId"],
                values=(src["sourceId"], src.get("label", ""), src.get("rootPath", ""), status_txt),
            )

        # Jobs table
        selected_jid = self.jobs_tree.selection()[0] if self.jobs_tree.selection() else None
        for item_id in self.jobs_tree.get_children():
            self.jobs_tree.delete(item_id)
        self.global_pause_var.set(bool(snap.get("globalLocalPaused", False)))
        local_paused_set = set(snap.get("localPausedJobs") or [])
        for job in snap.get("jobs") or []:
            jid = str(job.get("id") or "")
            phase = str(job.get("phase") or job.get("status") or "queued")
            if jid in local_paused_set or snap.get("globalLocalPaused"):
                phase_lbl = "本机已暂停"
            elif job.get("status") == "paused":
                phase_lbl = "NAS 端暂停"
            else:
                phase_lbl = phase
            self.jobs_tree.insert(
                "",
                tk.END,
                iid=jid,
                values=(
                    jid,
                    job.get("sourcePath", ""),
                    job.get("nasTargetPath", ""),
                    phase_lbl,
                    f"{job.get('percent', 0)}%",
                    job.get("lastSyncAt", ""),
                ),
            )
        if selected_jid and self.jobs_tree.exists(selected_jid):
            self.jobs_tree.selection_set(selected_jid)
        self._render_selected_job_detail()

        auto = snap.get("autostart") or {}
        if auto.get("supported"):
            self.autostart_cb.configure(state=tk.NORMAL)
            self.autostart_var.set(bool(auto.get("enabled")))
            self.autostart_note_var.set(
                f"当前已启用：{auto.get('command')}" if auto.get("enabled") else "当前未启用开机自启动（默认关闭）"
            )
        else:
            self.autostart_cb.configure(state=tk.DISABLED)
            self.autostart_var.set(False)
            self.autostart_note_var.set("当前非 Windows 桌面环境，开机自启项仅在 Windows 生效。")

        self.filter_patterns_var.set(", ".join(snap.get("filterPatterns") or []))
        self._refresh_log_viewer()

    def _render_selected_job_detail(self) -> None:
        sel = self.jobs_tree.selection()
        jid = sel[0] if sel else None
        job = next((j for j in (self._snapshot.get("jobs") or []) if j.get("id") == jid), None)
        if job is None:
            runs = self._snapshot.get("recentRuns") or []
            if runs:
                latest = runs[0]
                self.job_detail_var.set(
                    f"最近本地执行 ({latest.get('jobId')})：阶段 {latest.get('phase')}，"
                    f"新增/更新 {latest.get('backedUp', 0)}，未变 {latest.get('unchanged', 0)}，"
                    f"跳过 {latest.get('skipped', 0)}，失败 {latest.get('failed', 0)}"
                )
            else:
                self.job_detail_var.set("请选择上方一个备份任务查看详细进度与跳过/失败明细。")
            self._set_readonly_text(self.job_issues_text, "")
            return

        rep = job.get("reportSummary") if isinstance(job.get("reportSummary"), dict) else None
        if rep:
            self.job_detail_var.set(
                f"任务 {jid} · 进度 {job.get('percent', 0)}% ({job.get('transferredBytesText', '0 B / 0 B')}) | "
                f"新增/更新 {rep.get('backedUp', 0)} · 未变 {rep.get('unchanged', 0)} · "
                f"过滤 {rep.get('filtered', 0)} · 跳过 {rep.get('skipped', 0)} · 失败 {rep.get('failed', 0)}"
            )
            issues = rep.get("issues") or []
            lines = [f"[{it.get('kind')}] {it.get('path')} -> {it.get('reason')}" for it in issues]
            self._set_readonly_text(self.job_issues_text, "\n".join(lines) if lines else "暂无跳过或失败条目。")
        else:
            self.job_detail_var.set(
                f"任务 {jid} · 进度 {job.get('percent', 0)}% ({job.get('transferredBytesText', '0 B / 0 B')}) | "
                f"{job.get('lastSyncAt', '')}"
            )
            self._set_readonly_text(self.job_issues_text, "尚未完成首轮扫描或暂无异常条目。")

    @staticmethod
    def _set_readonly_text(widget: scrolledtext.ScrolledText, content: str) -> None:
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
            cfg = self.controller.config_store.config
            if not cfg.firstCloseNotified:
                cfg.firstCloseNotified = True
                self.controller.config_store.save()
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
    if not guard.acquire():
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
        tab_titles = [app.notebook.tab(tid, "text") for tid in app.notebook.tabs()]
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
