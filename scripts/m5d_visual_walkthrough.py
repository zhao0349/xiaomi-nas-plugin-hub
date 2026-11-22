#!/usr/bin/env python3
"""M5d Full-Client Visual Walkthrough & Basic Accessibility Audit Harness.

Simulates the 4 target client environments in a real Chromium browser via CDP:
1. PC Xiaomi NAS App Container (1280x800 @ DPR 1.25, /C:/plugin/... path, 20px host root font, Shadow DOM)
2. Mobile Xiaomi NAS App WebView (390x844 & 360x780 @ DPR 3, coarse touch, hover: none)
3. Desktop Chromium LAN Direct (1440x900 @ DPR 1, LAN login + authenticated + no-backdrop-blur fallback)
4. Mobile Chromium Browser (390x844 @ DPR 3, independent M5c workbenches, wheel/dual-line sheets, nested modals, dark QR)

Outputs PNG screenshots and a structured JSON audit report (`summary.json`).
Uses only Python standard library modules (zero external pip dependencies).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import importlib.util
import json
import mimetypes
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub.installer import HubInstaller
from hub.manifest import CATEGORY_LABELS
from hub.registry import atomic_write_json
from hub.server import HubWebServer
from hub.services.cloudsync_service import CloudProviderError, CloudSyncBackend, CloudSyncHTTPServer
from hub.services.dockerctl_service import DockerCtlBackend, DockerCtlHTTPServer
from hub.services.download_service import DownloadBackend, DownloadHTTPServer
from hub.services.pcbackup_service import PcBackupBackend, PcBackupHTTPServer
from hub.services.webdav_service import WebdavBackend, WebdavHTTPServer
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached


def _load_devicemanager_module() -> Any:
    dm_server_path = REPO_ROOT / "adapters" / "devicemanager" / "runtime" / "server.py"
    spec = importlib.util.spec_from_file_location("m5d_dm_server", dm_server_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["m5d_dm_server"] = mod
    spec.loader.exec_module(mod)
    return mod


def find_chromium_binary() -> str:
    env_bin = os.environ.get("CHROME_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for name in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "msedge",
        "chrome",
    ):
        found = shutil.which(name)
        if found:
            return found
    win_candidates = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    for cand in win_candidates:
        if cand.is_file():
            return str(cand)
    raise RuntimeError("No Chromium/Chrome/Edge executable found on this machine")


# ---------------------------------------------------------------------------
# Minimal RFC 6455 WebSocket Client for Chrome DevTools Protocol (stdlib only)
# ---------------------------------------------------------------------------


class CDPClient:
    def __init__(self, ws_url: str, timeout: float = 30.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket handshake closed unexpectedly")
            buf += chunk
        header_part, self._rx_buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in header_part.splitlines()[0]:
            raise RuntimeError(f"CDP WebSocket handshake failed: {header_part!r}")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        )
        if expected_accept not in header_part:
            raise RuntimeError("Invalid Sec-WebSocket-Accept in CDP handshake")
        self._next_id = 0
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def _recv_exact(self, n: int) -> bytes:
        while len(self._rx_buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise RuntimeError("CDP WebSocket closed mid-frame")
            self._rx_buf += chunk
        out, self._rx_buf = self._rx_buf[:n], self._rx_buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask_key = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> dict[str, Any]:
        fragments = bytearray()
        while True:
            b0, b1 = self._recv_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            data = self._recv_exact(length)
            if masked:
                data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
            if opcode == 0x8:
                raise RuntimeError("CDP WebSocket closed by browser")
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            fragments.extend(data)
            if fin:
                return json.loads(fragments.decode("utf-8"))

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        msg = {"id": req_id, "method": method, "params": params or {}}
        self._send_frame(0x1, json.dumps(msg).encode("utf-8"))
        while True:
            incoming = self._recv_message()
            if incoming.get("id") == req_id:
                if "error" in incoming:
                    raise RuntimeError(f"CDP {method} failed: {incoming['error']}")
                return incoming.get("result", {})
            ev_method = incoming.get("method", "")
            ev_params = incoming.get("params", {})
            if ev_method == "Runtime.exceptionThrown":
                details = ev_params.get("exceptionDetails", {})
                self.page_errors.append(str(details.get("text") or details))
            elif ev_method == "Runtime.consoleAPICalled":
                if ev_params.get("type") == "error":
                    args_txt = " ".join(
                        str(a.get("value") or a.get("description") or "")
                        for a in ev_params.get("args", [])
                    )
                    self.console_errors.append(args_txt)
            elif ev_method == "Security.securityStateChanged":
                pass

    def eval_js(self, expression: str, await_promise: bool = True) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS evaluation exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def screenshot(self, out_path: Path, full_page: bool = False) -> None:
        params: dict[str, Any] = {"format": "png"}
        if full_page:
            self.eval_js(
                """(() => {
                  window.scrollTo(0, 0);
                  for (const r of [document, document.getElementById('managedPluginView')?.shadowRoot]) {
                    const tb = r?.querySelector?.('.hg-topbar');
                    if (tb) tb.dataset.prevPos = tb.style.position || '';
                    if (tb) tb.style.position = 'relative';
                  }
                })()"""
            )
            metrics = self.call("Page.getLayoutMetrics")
            cs = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
            width = max(320, int(cs.get("width", 1280)))
            height = min(4200, max(480, int(cs.get("height", 800))))
            params["clip"] = {"x": 0, "y": 0, "width": width, "height": height, "scale": 1}
            params["captureBeyondViewport"] = True
        try:
            res = self.call("Page.captureScreenshot", params)
        finally:
            if full_page:
                self.eval_js(
                    """(() => {
                      for (const r of [document, document.getElementById('managedPluginView')?.shadowRoot]) {
                        const tb = r?.querySelector?.('.hg-topbar');
                        if (tb) tb.style.position = tb.dataset.prevPos || '';
                      }
                    })()"""
                )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(base64.b64decode(res["data"]))


# ---------------------------------------------------------------------------
# Realistic Signed Catalog + DeviceManager Fixture Server + Gateway Proxy
# ---------------------------------------------------------------------------

SVG_ICON_TEMPLATE = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" fill="none">
  <rect x="4" y="4" width="40" height="40" rx="12" fill="#1664FF" fill-opacity="0.14"/>
  <rect x="12" y="12" width="24" height="24" rx="7" stroke="#1664FF" stroke-width="2.4"/>
  <circle cx="24" cy="24" r="4.5" fill="#0EA5E9"/>
</svg>
"""


def build_walkthrough_fixture(root: Path) -> tuple[HubInstaller, Path, str]:
    """Create a signed 8-plugin catalog showcasing all 6 card states for visual inspection."""
    priv_pem = root / "keys" / "repo-private.pem"
    pub_pem = root / "keys" / "repo-public.pem"
    ensure_signing_key(priv_pem, pub_pem, create=True)
    catalog_dir = root / "catalog"
    icons_dir = catalog_dir / "icons"
    pkgs_dir = catalog_dir / "packages"
    icons_dir.mkdir(parents=True, exist_ok=True)
    pkgs_dir.mkdir(parents=True, exist_ok=True)

    plugins_spec = [
        ("devicemanager", "设备管家", "monitoring", "1.0.0-hub.1", 11001, 18080, "系统遥测、24h 历史趋势、SMART 休眠保护与 UPS 断电守护"),
        ("dockerctl", "Docker 容器管理", "container", "1.0.0-hub.1", 11003, 9302, "容器启停、镜像按拉取时间排序、Compose 编排与日志审计"),
        ("pcbackup", "PC 增量备份", "backup", "1.6.5-hub.1", 11004, 9303, "电脑文件夹分片断点增量备份，严格区分本机与 NAS 目标"),
        ("qbittorrent", "qBittorrent 下载器", "download", "4.6.5-hub.1", 11005, 9304, "BT / 磁力种子高速下载与做种限速管理"),
        ("motrix", "Motrix 全能下载", "download", "0.3.30-hub.1", 11006, 18000, "HTTP / BT 多线程下载，支持 HyperGlass 深浅色桥接"),
        ("webdav", "WebDAV 文件桥接", "files", "1.1.0-hub.1", 11007, 9305, "HTTPS 5006 文件共享与远程 WebDAV 双向定时同步"),
        ("115sync", "115 网盘同步", "backup", "1.2.0-hub.1", 11008, 9306, "App ID 先验后存、扫码授权与按账号隔离双向同步"),
        ("aliyundrivesync", "阿里云盘同步", "backup", "1.2.0-hub.1", 11009, 9307, "OpenAPI 扫码登录、两级安全退出与目录增量同步"),
    ]

    pkg_entries: list[dict[str, Any]] = []
    manifests_by_id: dict[str, dict[str, Any]] = {}
    for pid, name, cat, ver, app_id, port, summary in plugins_spec:
        icon_rel = f"icons/{pid}.svg"
        (catalog_dir / icon_rel).write_text(SVG_ICON_TEMPLATE, encoding="utf-8")
        staging = root / "staging" / pid
        (staging / "runtime").mkdir(parents=True, exist_ok=True)
        (staging / "ui").mkdir(parents=True, exist_ok=True)
        (staging / "icon").mkdir(parents=True, exist_ok=True)
        (staging / "config").mkdir(parents=True, exist_ok=True)
        (staging / "runtime" / "server.py").write_text("# stub\n", encoding="utf-8")
        (staging / "ui" / "index.html").write_text("<!doctype html><title>stub</title>", encoding="utf-8")
        (staging / "icon" / f"{pid}.icon").write_text(SVG_ICON_TEMPLATE, encoding="utf-8")
        (staging / "config" / f"xiaomi-{pid}.service").write_text("[Unit]\nDescription=stub\n", encoding="utf-8")
        (staging / "config" / f"xiaomi-{pid}.conf").write_text("# stub\n", encoding="utf-8")
        manifest = {
            "schemaVersion": 1,
            "id": pid,
            "name": name,
            "version": ver,
            "pluginId": app_id,
            "port": port,
            "firstPartySocketBridge": True,
            "paths": {
                "releaseRoot": f"/data/plugin/xiaomi-{pid}",
                "uiKey": pid,
                "iconName": f"{pid}.icon",
            },
            "service": f"xiaomi-{pid}.service",
            "nginx": f"xiaomi-{pid}.conf",
            "healthPath": "/healthz",
            "registry": {
                "status": "running",
                "info": {"id": app_id, "name": name, "version": ver},
                "frontend": {"title": name, "url": f"/plugin/{{uid}}/{pid}/"},
            },
        }
        manifests_by_id[pid] = manifest
        (staging / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        zip_rel = f"packages/{pid}-{ver}.zip"
        zip_path = catalog_dir / zip_rel
        pack_deterministic_zip(staging, zip_path)
        sign_detached(zip_path, priv_pem, catalog_dir / f"{zip_rel}.sig")
        pkg_entries.append(
            {
                "id": pid,
                "name": name,
                "version": ver,
                "pluginId": app_id,
                "port": port,
                "category": cat,
                "summary": summary,
                "firstPartySocketBridge": True,
                "bundle": zip_rel,
                "signature": f"{zip_rel}.sig",
                "sha256": sha256_digest(zip_path),
                "size": zip_path.stat().st_size,
                "icon": icon_rel,
            }
        )

    catalog_json = {
        "schemaVersion": 1,
        "name": "Xiaomi NAS Plugin Hub",
        "generatedAt": "2026-11-13T00:00:00Z",
        "categories": [{"id": k, "label": v} for k, v in CATEGORY_LABELS.items()],
        "packages": pkg_entries,
    }
    cat_file = catalog_dir / "catalog.json"
    cat_file.write_text(json.dumps(catalog_json, ensure_ascii=False, indent=2), encoding="utf-8")
    sign_detached(cat_file, priv_pem, catalog_dir / "catalog.json.sig")

    nas_root = root / "nas_root"
    reg_file = nas_root / "data/plugin/u10001.list"
    state_dir = nas_root / "data/plugin/plugin-hub/state"
    state_dir.mkdir(parents=True, exist_ok=True)

    # Populate official apps + diverse states:
    # - devicemanager: installed
    # - dockerctl: installed
    # - pcbackup: update_available (1.6.4-hub.1 < 1.6.5-hub.1)
    # - qbittorrent: rollback_available (4.6.6-test.1 > 4.6.5-hub.1)
    # - motrix: external (in registry only, not in Hub state_dir)
    # - webdav: entry_missing (in Hub state_dir, missing from registry)
    # - 115sync, aliyundrivesync: not_installed
    reg_dict = {
        "xunlei": {"status": "running", "info": {"id": 1001, "name": "迅雷下载", "version": "3.18.2"}},
        "baidunetdisk": {"status": "running", "info": {"id": 1002, "name": "百度网盘", "version": "2.4.0"}},
        "devicemanager": {"status": "running", "info": {"id": 11001, "name": "设备管家", "version": "1.0.0-hub.1"}},
        "dockerctl": {"status": "running", "info": {"id": 11003, "name": "Docker 容器管理", "version": "1.0.0-hub.1"}},
        "pcbackup": {"status": "running", "info": {"id": 11004, "name": "PC 增量备份", "version": "1.6.4-hub.1"}},
        "qbittorrent": {"status": "running", "info": {"id": 11005, "name": "qBittorrent 下载器", "version": "4.6.6-test.1"}},
        "motrix": {"status": "running", "info": {"id": 11006, "name": "Motrix 全能下载", "version": "0.3.30"}},
    }
    atomic_write_json(reg_file, reg_dict)

    for pid, ver in (
        ("devicemanager", "1.0.0-hub.1"),
        ("dockerctl", "1.0.0-hub.1"),
        ("pcbackup", "1.6.4-hub.1"),
        ("qbittorrent", "4.6.6-test.1"),
        ("webdav", "1.1.0-hub.1"),
    ):
        manifest_obj = json.loads(json.dumps(manifests_by_id[pid]))
        manifest_obj["version"] = ver
        atomic_write_json(
            state_dir / f"{pid}.json",
            {
                "id": pid,
                "managed": True,
                "userId": "u10001",
                "version": ver,
                "manifest": manifest_obj,
            },
        )

    installer = HubInstaller(
        catalog_dir=catalog_dir,
        public_key=pub_pem,
        user_id="u10001",
        root=nas_root,
        execute_system=False,
    )
    admin_token_file = root / "admin-token"
    admin_token = "m5d-walkthrough-admin-secret-token"
    admin_token_file.write_text(admin_token + "\n", encoding="utf-8")
    return installer, admin_token_file, admin_token


class MockDeviceMonitorBackend:
    """Deterministic RP05 telemetry backend supporting normal ADAPTER and UPS countdown states."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.emergency_ups = False
        self.policy_enabled = True
        now_ms = int(time.time() * 1000)
        self.points: list[dict[str, Any]] = []
        for idx in range(60):
            ts = now_ms - (59 - idx) * 60_000
            self.points.append(
                {
                    "at": ts,
                    "cpuPercent": round(18.0 + (idx % 12) * 3.8, 1),
                    "memoryPercent": round(46.5 + (idx % 9) * 1.7, 1),
                    "storagePercent": 78.9,
                    "maxTempCelsius": round(47.0 + (idx % 8) * 1.4, 1),
                    "networkBps": 16_700_000 + idx * 430_000,
                    "diskIoBps": 47_500_000 if idx % 5 == 0 else 1_840_000,
                }
            )

    def get_live_snapshot(self) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        if self.emergency_ups:
            ups = {
                "available": True,
                "state": "UPS",
                "health": "HEALTH",
                "policyEnabled": self.policy_enabled,
                "shutdownAfterSec": 300,
                "timer": {
                    "active": bool(self.policy_enabled),
                    "elapsedSec": 118 if self.policy_enabled else 0,
                    "remainingSec": 182 if self.policy_enabled else None,
                    "startedAt": "14:26:08",
                    "bootId": "rp05-boot-01",
                },
            }
        else:
            ups = {
                "available": True,
                "state": "ADAPTER",
                "health": "HEALTH",
                "policyEnabled": self.policy_enabled,
                "shutdownAfterSec": 300,
                "timer": {
                    "active": False,
                    "elapsedSec": 0,
                    "remainingSec": None,
                    "startedAt": None,
                    "bootId": "rp05-boot-01",
                },
            }
        return {
            "ok": True,
            "sampledAtMs": now_ms,
            "updatedAt": "14:28:06",
            "hostname": "Xiaomi-NAS-RP05",
            "kernel": "6.6.35-yocto-standard aarch64",
            "uptimeSec": 412_980,
            "cpu": {
                "percent": 26.4,
                "cores": 4,
                "load": {"load1": 0.68, "load5": 0.54, "load15": 0.41},
                "source": "proc_stat",
            },
            "memory": {
                "totalBytes": 4_005_056_512,
                "usedBytes": 1_892_679_680,
                "availableBytes": 2_112_376_832,
                "percent": 47.3,
                "swapTotalBytes": 0,
                "swapUsedBytes": 0,
            },
            "storage": {
                "mount": "/nas/pool0",
                "available": True,
                "totalBytes": 8_001_563_222_016,
                "usedBytes": 6_313_233_382_170,
                "freeBytes": 1_688_329_839_846,
                "percent": 78.9,
            },
            "network": {
                "interfaces": ["eth0"],
                "rxBps": 42_865_152,
                "txBps": 11_403_264,
                "unit": "B/s",
                "source": "proc_net_dev",
            },
            "diskIo": {
                "devices": ["sda", "sdb"],
                "readBps": 68_157_440,
                "writeBps": 31_457_280,
                "unit": "B/s",
                "source": "proc_diskstats",
            },
            "sensors": {
                "temperatures": [
                    {"id": "soc_thermal", "label": "Cortex-A55 SoC 核心", "celsius": 52.4},
                    {"id": "board_ntc", "label": "主板供电区 NTC", "celsius": 46.8},
                    {"id": "sata_backplane", "label": "SATA 背板通道", "celsius": 41.2},
                ],
                "fans": [
                    {"id": "pwm_fan0", "label": "系统主散热风扇", "rpm": 1480},
                ],
                "summary": {
                    "maxCelsius": 52.4,
                    "avgCelsius": 46.8,
                    "fanCount": 1,
                },
            },
            "ups": ups,
        }

    def get_details(self) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        return {
            "ok": True,
            "sampledAtMs": now_ms,
            "history": {
                "intervalSec": 60,
                "maxPoints": 1440,
                "points": self.points,
            },
            "drives": {
                "available": True,
                "cachedAtMs": now_ms - 18_000,
                "ttlSec": 300,
                "standbyProtected": True,
                "items": [
                    {
                        "device": "/dev/sda",
                        "model": "WDC WD40EFZX-68AWUN0",
                        "serial": "WD-WX42D91****",
                        "capacityBytes": 4_000_787_030_016,
                        "rotationRate": 5400,
                        "standby": False,
                        "smartAvailable": True,
                        "smartPassed": True,
                        "temperatureCelsius": 37.0,
                        "powerOnHours": 6420,
                        "reallocatedSectors": 0,
                        "pendingSectors": 0,
                        "offlineUncorrectable": 0,
                        "crcErrors": 0,
                    },
                    {
                        "device": "/dev/sdb",
                        "model": "ST4000VN006-3CW104",
                        "serial": "ZW618K****",
                        "capacityBytes": 4_000_787_030_016,
                        "rotationRate": 5400,
                        "standby": True,
                        "smartAvailable": False,
                        "smartPassed": None,
                        "temperatureCelsius": None,
                        "powerOnHours": None,
                        "reallocatedSectors": None,
                        "pendingSectors": None,
                        "offlineUncorrectable": None,
                        "crcErrors": None,
                    },
                ],
            },
            "docker": {
                "available": True,
                "serviceActive": True,
                "version": "26.1.4",
                "cachedAtMs": now_ms - 3_000,
                "statsTtlSec": 10,
                "counts": {"total": 3, "running": 2, "exited": 1, "other": 0},
                "containers": [
                    {
                        "id": "8f21c0ffee01",
                        "name": "miot_central",
                        "image": "registry.mi.com/nas/miot-central:2.4.1",
                        "state": "running",
                        "status": "Up 4 days",
                        "ports": "host-net",
                        "system": True,
                        "stats": {
                            "cpuPercent": "1.8%",
                            "memoryUsage": "92.0MiB / 3.73GiB",
                            "memoryPercent": "2.4%",
                            "networkIo": "128MB / 64MB",
                            "blockIo": "14MB / 3MB",
                            "pids": "24",
                        },
                    },
                    {
                        "id": "9a34beef9912",
                        "name": "motrix-server",
                        "image": "xiaomi-nas/motrix:0.3.30",
                        "state": "running",
                        "status": "Up 2 days",
                        "ports": "127.0.0.1:16800->16800/tcp",
                        "system": False,
                        "stats": {
                            "cpuPercent": "4.2%",
                            "memoryUsage": "142.0MiB / 3.73GiB",
                            "memoryPercent": "3.7%",
                            "networkIo": "8.4GB / 412MB",
                            "blockIo": "220MB / 8.4GB",
                            "pids": "19",
                        },
                    },
                    {
                        "id": "7c11dead0034",
                        "name": "qbittorrent-nox",
                        "image": "linuxserver/qbittorrent:4.6.5",
                        "state": "exited",
                        "status": "Exited (0) 5 hours ago",
                        "ports": "",
                        "system": False,
                        "stats": None,
                    },
                ],
            },
        }

    def set_ups_policy(
        self,
        enabled: bool,
        *,
        client_id: str | None = None,
        client_seq: int | None = None,
    ) -> dict[str, Any]:
        self.policy_enabled = bool(enabled)
        snap = self.get_live_snapshot()
        return {"ok": True, "applied": True, "ups": snap["ups"]}


class WalkthroughDownloadDriver:
    def __init__(self) -> None:
        self._seq = 0
        self._tasks_by_gid: dict[str, tuple[Path, str]] = {}

    def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
        self._seq += 1
        gid = f"walk-gid-{self._seq}"
        self._tasks_by_gid[gid] = (host_save_dir, task_name)
        return gid

    def apply_action(self, _engine_gid: str, _action: str) -> None:
        return None

    def apply_speed_limits(self, _download_mib: int, _upload_mib: int) -> None:
        return None

    def query_task_completion(self, engine_gid: str) -> dict[str, Any]:
        save_dir, name = self._tasks_by_gid[engine_gid]
        return {
            "status": "downloading",
            "downloadedBytes": 420_000_000,
            "totalBytes": 1_280_000_000,
            "downloadSpeedBytes": 28_500_000,
            "uploadSpeedBytes": 1_800_000,
            "engineCompleted": False,
            "files": [{"path": str(save_dir / name), "size": 420_000_000}],
        }


class WalkthroughCloudGateway:
    def __init__(self, provider_id: str) -> None:
        self.provider_id = provider_id
        self.next_poll_result: dict[str, Any] = {"status": "pending"}
        self._seq = 0

    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, Any]:
        if not app_id or "invalid" in app_id:
            raise CloudProviderError("invalid_app_id", "此 App ID 不可用")
        self._seq += 1
        qr_url = (
            f"https://qrcode.115.com/scan/{app_id}-{self._seq}"
            if provider_id == "115sync"
            else f"https://openapi.alipan.com/qr/{app_id}-{self._seq}"
        )
        return {
            "qrCodeToken": f"{provider_id}-walk-tok-{self._seq}",
            "qrUrl": qr_url,
            "expiresInSec": 300,
        }

    def poll_device_auth(self, _provider_id: str, _app_id: str, _qr_code_token: str) -> dict[str, Any]:
        return dict(self.next_poll_result)

    def probe_account_health(self, _provider_id: str, _app_id: str, _access_token: str) -> dict[str, Any]:
        return {"ok": True}


class AppGatewayServer(ThreadingHTTPServer):
    """Simulates Xiaomi NAS Nginx + native_entry.py gateway for Hub Store + all 8 first-party apps."""

    daemon_threads = True

    def __init__(self, hub_port: int, plugin_ports: dict[str, int], proxy_token: str) -> None:
        self.hub_port = hub_port
        self.plugin_ports = dict(plugin_ports)
        self.proxy_token = proxy_token
        super().__init__(("127.0.0.1", 0), AppGatewayHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class AppGatewayHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _proxy(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        raw_path = parsed.path
        # Support Windows Xiaomi App drive-letter path rewrite (/C:/plugin/10001/pluginhub/...)
        norm_path = re.sub(r"^/[A-Za-z]:(?=/plugin/)", "", raw_path)
        query = f"?{parsed.query}" if parsed.query else ""

        app_names = "|".join(re.escape(k) for k in self.server.plugin_ports.keys())  # type: ignore[attr-defined]
        m_app = re.fullmatch(
            rf"(/plugin/(?:u?10001)/(?:pluginhub/apps/({app_names})|({app_names})))(/.*)?",
            norm_path,
        )
        m_hub = re.fullmatch(r"(/plugin/(?:u?10001)/pluginhub)(/.*)?", norm_path)
        market_path = "/plugin/10001/pluginhub/"
        if m_app:
            public_prefix = m_app.group(1)
            pid = m_app.group(2) or m_app.group(3)
            subpath = m_app.group(4) or "/"
            target_port = self.server.plugin_ports[pid]  # type: ignore[attr-defined]
            backend_prefix = f"/plugin/u10001/{pid}"
        elif m_hub:
            public_prefix = m_hub.group(1)
            subpath = m_hub.group(2) or "/"
            target_port = self.server.hub_port  # type: ignore[attr-defined]
            backend_prefix = "/plugin/u10001/pluginhub"
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not found")
            return

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""
        fwd_headers = {
            "Host": self.headers.get("Host", "127.0.0.1"),
            "X-Xiaomi-Proxy-Token": self.server.proxy_token,  # type: ignore[attr-defined]
            "X-Xiaomi-Authenticated-User": "u10001",
            "X-Xiaomi-Client-Verify": "SUCCESS",
            "X-Xiaomi-Client-DN": "CN=u10001",
        }
        for hdr in (
            "Cookie",
            "Content-Type",
            "Accept",
            "X-CSRF-Token",
            "X-Hub-Session",
            "X-DeviceManager-Session",
            "X-Dockerctl-Session",
            "X-Pcbackup-Session",
            "X-Webdav-Session",
            "X-Qbittorrent-Session",
            "X-Motrix-Session",
            "X-115sync-Session",
            "X-Aliyundrivesync-Session",
            "Origin",
            "Sec-Fetch-Site",
        ):
            if self.headers.get(hdr):
                fwd_headers[hdr] = self.headers[hdr]

        conn = http.client.HTTPConnection("127.0.0.1", target_port, timeout=15)
        try:
            conn.request(self.command, backend_prefix + subpath + query, body, fwd_headers)
            resp = conn.getresponse()
            resp_body = resp.read()
            ctype = (resp.getheader("Content-Type") or "").lower()
            if ctype.startswith("text/html"):
                resp_body = resp_body.replace(b"__COMMUNITY_BASE_PATH__", public_prefix.encode("utf-8"))
                resp_body = resp_body.replace(b"__PLUGIN_MARKET_PATH__", market_path.encode("utf-8"))
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                kl = k.lower()
                if kl in ("content-length", "transfer-encoding", "server", "date"):
                    continue
                if kl == "set-cookie":
                    v = v.replace(f"Path={backend_prefix}/", f"Path={public_prefix}/")
                    v = re.sub(r";\s*Secure\b", "", v, flags=re.IGNORECASE)
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)
        finally:
            conn.close()

    def do_GET(self) -> None:
        self._proxy()

    def do_POST(self) -> None:
        self._proxy()


# ---------------------------------------------------------------------------
# In-Browser DOM Geometry & Basic Accessibility Audit Probe
# ---------------------------------------------------------------------------

AUDIT_PROBE_JS = r"""
(() => {
  const parseRgba = (str) => {
    if (!str) return [0, 0, 0, 0];
    const m = str.match(/rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*[,/]\s*([\d.]+))?\s*\)/i);
    if (!m) return [0, 0, 0, 0];
    return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
  };
  const blend = (fg, bg) => {
    const a = fg[3] + bg[3] * (1 - fg[3]);
    if (a <= 0) return [255, 255, 255, 0];
    return [
      (fg[0] * fg[3] + bg[0] * bg[3] * (1 - fg[3])) / a,
      (fg[1] * fg[3] + bg[1] * bg[3] * (1 - fg[3])) / a,
      (fg[2] * fg[3] + bg[2] * bg[3] * (1 - fg[3])) / a,
      a,
    ];
  };
  const luminance = (rgb) => {
    const chan = rgb.slice(0, 3).map((v) => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * chan[0] + 0.7152 * chan[1] + 0.0722 * chan[2];
  };
  const contrastRatio = (c1, c2) => {
    const l1 = luminance(c1);
    const l2 = luminance(c2);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };
  const effectiveBg = (el) => {
    const layers = [];
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const bg = parseRgba(getComputedStyle(cur).backgroundColor);
      if (bg[3] > 0) layers.push(bg);
      if (bg[3] >= 0.999) break;
      cur = cur.parentElement || (cur.getRootNode && cur.getRootNode().host) || null;
    }
    const ownerBody = (el.ownerDocument && el.ownerDocument.body) || document.body;
    const rootBg = parseRgba(getComputedStyle(ownerBody).backgroundColor);
    let acc = rootBg[3] > 0 ? rootBg : [242, 245, 249, 1];
    for (let i = layers.length - 1; i >= 0; i--) {
      acc = blend(layers[i], acc);
    }
    return acc;
  };
  const isBoxRendered = (el) => {
    if (!el || el.hidden) return false;
    let cur = el;
    while (cur && cur.nodeType === 1) {
      if (cur.hidden) return false;
      const st = getComputedStyle(cur);
      if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
      cur = cur.parentElement || (cur.getRootNode && cur.getRootNode().host) || null;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const isVisible = (el) => Boolean(isBoxRendered(el) && !el.closest('[aria-hidden="true"]'));
  const collectRoots = () => {
    const roots = [document];
    const mpv = document.getElementById('managedPluginView');
    if (mpv && mpv.shadowRoot && !mpv.hidden) {
      roots.push(mpv.shadowRoot);
      const frame = mpv.shadowRoot.querySelector('iframe.managed-plugin-frame');
      try {
        if (frame && frame.contentDocument && isBoxRendered(frame)) {
          roots.push(frame.contentDocument);
        }
      } catch (e) {}
    }
    return roots;
  };
  const hasAccessibleName = (el, rootDoc) => {
    if (el.getAttribute('aria-label')?.trim()) return true;
    const labelledBy = el.getAttribute('aria-labelledby')?.trim();
    if (labelledBy) {
      const ref = rootDoc.getElementById ? rootDoc.getElementById(labelledBy) : document.getElementById(labelledBy);
      if (ref && ref.textContent?.trim()) return true;
    }
    if (el.id) {
      const lbl = rootDoc.querySelector(`label[for="${CSS.escape(el.id)}"]`) || document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lbl && lbl.textContent?.trim()) return true;
    }
    const parentLabel = el.closest('label');
    if (parentLabel && parentLabel.textContent?.trim()) return true;
    if (el.tagName === 'BUTTON' && el.textContent?.trim()) return true;
    if (el.getAttribute('title')?.trim()) return true;
    return false;
  };

  const unlabeledControls = [];
  const clippedButtons = [];
  const contrastWarnings = [];
  const roots = collectRoots();

  for (const root of roots) {
    const controls = root.querySelectorAll('button, input:not([type="hidden"]), select, textarea');
    for (const el of controls) {
      if (!isVisible(el)) continue;
      if (!hasAccessibleName(el, root)) {
        unlabeledControls.push({
          tag: el.tagName.toLowerCase(),
          type: el.getAttribute('type') || '',
          className: el.className || '',
          placeholder: el.getAttribute('placeholder') || '',
          id: el.id || '',
        });
      }
      if (el.tagName === 'BUTTON') {
        const st = getComputedStyle(el);
        if (st.overflowX === 'hidden' && el.scrollWidth > el.clientWidth + 2) {
          clippedButtons.push({
            text: el.textContent?.trim().slice(0, 40),
            clientWidth: el.clientWidth,
            scrollWidth: el.scrollWidth,
          });
        }
      }
    }

    const dialogs = root.querySelectorAll('[role="dialog"]');
    for (const dlg of dialogs) {
      if (!isVisible(dlg)) continue;
      if (dlg.getAttribute('aria-modal') !== 'true') {
        unlabeledControls.push({ tag: 'dialog-missing-aria-modal', className: dlg.className });
      }
    }

    const sampleSelectors = [
      '.hg-brand-title',
      '.hg-plugin-title',
      '.hg-plugin-summary',
      '.hg-status-label',
      '.hg-dm-card-label',
      '.hg-dm-card-sub',
      '.hg-dm-status-pill',
      '.hg-field-label',
    ];
    for (const sel of sampleSelectors) {
      const node = root.querySelector(sel);
      if (!node || !isVisible(node)) continue;
      const fg = blend(parseRgba(getComputedStyle(node).color), effectiveBg(node));
      const bg = effectiveBg(node);
      const ratio = Number(contrastRatio(fg, bg).toFixed(2));
      const fontSize = parseFloat(getComputedStyle(node).fontSize || '14');
      const minRatio = fontSize >= 18 ? 3.0 : 4.5;
      if (ratio < minRatio) {
        contrastWarnings.push({
          selector: sel,
          text: (node.textContent || '').trim().slice(0, 30),
          ratio,
          minRatio,
          fontSize,
        });
      }
    }
  }

  // Specific inner-control geometry checks (uses `isBoxRendered` because decorative lenses/tracks carry `aria-hidden="true"`)
  const innerChecks = {};
  for (const root of roots) {
    const searchInput = root.querySelector('.hg-search-input');
    const searchClear = root.querySelector('.hg-search-clear');
    if (searchInput && searchClear && isBoxRendered(searchInput) && isBoxRendered(searchClear)) {
      const ir = searchInput.getBoundingClientRect();
      const cr = searchClear.getBoundingClientRect();
      innerChecks.searchClearInside = {
        withinHorizontalBounds: cr.left >= ir.left && cr.right <= ir.right + 1,
        withinVerticalBounds: cr.top >= ir.top - 1 && cr.bottom <= ir.bottom + 1,
        centerDeltaY: Number(Math.abs((ir.top + ir.height / 2) - (cr.top + cr.height / 2)).toFixed(2)),
      };
    }
    const upsTrack = root.querySelector('.hg-ups-slider');
    if (upsTrack && isBoxRendered(upsTrack)) {
      const tr = upsTrack.getBoundingClientRect();
      const beforeSt = getComputedStyle(upsTrack, '::before');
      const tw = parseFloat(beforeSt.width || '0');
      const th = parseFloat(beforeSt.height || '0');
      const tl = parseFloat(beforeSt.left || '0');
      const tt = parseFloat(beforeSt.top || '0');
      innerChecks.upsToggle = {
        trackWidth: Number(tr.width.toFixed(1)),
        trackHeight: Number(tr.height.toFixed(1)),
        thumbWidth: beforeSt.width,
        thumbHeight: beforeSt.height,
        thumbTop: beforeSt.top,
        thumbLeft: beforeSt.left,
        thumbFitsTrack: tw > 0 && th > 0 && tl >= 0 && tt >= 0 && tw <= tr.width && th <= tr.height,
      };
    }
    const wheelViewport = root.querySelector('.hg-wheel-viewport');
    const wheelLens = root.querySelector('.hg-wheel-lens');
    const selectedWheelItem = root.querySelector('.hg-wheel-row.is-center');
    if (
      wheelViewport &&
      wheelLens &&
      selectedWheelItem &&
      isBoxRendered(wheelViewport) &&
      isBoxRendered(wheelLens) &&
      isBoxRendered(selectedWheelItem)
    ) {
      const vr = wheelViewport.getBoundingClientRect();
      const lr = wheelLens.getBoundingClientRect();
      const ir = selectedWheelItem.getBoundingClientRect();
      const lensCenterY = lr.top + lr.height / 2;
      const itemCenterY = ir.top + ir.height / 2;
      innerChecks.wheelLensAlignment = {
        rowCount: wheelViewport.querySelectorAll('.hg-wheel-row').length,
        viewportHeight: Number(vr.height.toFixed(1)),
        lensHeight: Number(lr.height.toFixed(1)),
        itemHeight: Number(ir.height.toFixed(1)),
        lensCenterY: Number(lensCenterY.toFixed(1)),
        itemCenterY: Number(itemCenterY.toFixed(1)),
        deltaY: Number(Math.abs(lensCenterY - itemCenterY).toFixed(2)),
        lensInsideViewport: lr.top >= vr.top - 1 && lr.bottom <= vr.bottom + 1,
      };
    }
    const qrFrame = root.querySelector('.hg-qr-quiet-box');
    if (qrFrame && isBoxRendered(qrFrame)) {
      innerChecks.qrFrameBg = getComputedStyle(qrFrame).backgroundColor;
    }
    const chartShell = root.querySelector('.hg-chart-shell');
    const chartWell = root.querySelector('.hg-chart-recessed-well');
    const chartSvg = root.querySelector('.hg-chart-svg');
    const chartReadout = root.querySelector('.hg-chart-readout');
    if (chartWell && isBoxRendered(chartWell)) {
      const wr = chartWell.getBoundingClientRect();
      const sr = chartSvg && isBoxRendered(chartSvg) ? chartSvg.getBoundingClientRect() : null;
      const shellRect = chartShell && isBoxRendered(chartShell) ? chartShell.getBoundingClientRect() : wr;
      const rr = chartReadout && isBoxRendered(chartReadout) ? chartReadout.getBoundingClientRect() : null;
      innerChecks.chartWell = {
        width: Math.round(wr.width),
        height: Math.round(wr.height),
        svgFitsHorizontally: Boolean(sr && sr.left >= wr.left - 1 && sr.right <= wr.right + 1),
        readoutFitsHorizontally: Boolean(rr && rr.left >= shellRect.left - 1 && rr.right <= shellRect.right + 1),
      };
    }
  }

  let horizontalOverflowPx = Math.max(0, document.documentElement.scrollWidth - window.innerWidth);
  const mpvFrame = document.getElementById('managedPluginView')?.shadowRoot?.querySelector('iframe.managed-plugin-frame');
  try {
    if (mpvFrame && isBoxRendered(mpvFrame) && mpvFrame.contentDocument && mpvFrame.contentWindow) {
      horizontalOverflowPx = Math.max(
        horizontalOverflowPx,
        Math.max(0, mpvFrame.contentDocument.documentElement.scrollWidth - mpvFrame.contentWindow.innerWidth)
      );
    }
  } catch (e) {}

  return {
    htmlLang: document.documentElement.lang,
    title: document.title,
    theme: document.documentElement.getAttribute('data-theme'),
    innerWidth: window.innerWidth,
    scrollWidth: document.documentElement.scrollWidth,
    horizontalOverflowPx,
    unlabeledControls,
    clippedButtons,
    contrastWarnings,
    innerChecks,
  };
})()
"""


def run_walkthrough(output_dir: Path) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    dm_mod = _load_devicemanager_module()
    chrome_bin = find_chromium_binary()

    with tempfile.TemporaryDirectory(prefix="m5d-fixture-") as tmp:
        tmp_root = Path(tmp)
        installer, admin_token_file, admin_token = build_walkthrough_fixture(tmp_root)
        proxy_token = "m5d-gateway-proxy-secret"

        pool_mount = tmp_root / "pool"
        for dname in ("Photos", "FamilyVideo", "MediaLibrary", "WorkArchive", "Documents"):
            (pool_mount / "u10001" / "data" / dname).mkdir(parents=True, exist_ok=True)

        hub_app_srv = HubWebServer(
            ("127.0.0.1", 0),
            installer=installer,
            admin_secret=admin_token,
            dev=False,
            admin_users={"u10001", "10001"},
            trusted_proxy=True,
            proxy_token=proxy_token,
            require_account_header=True,
            state_dir=tmp_root / "hub_app_state",
        )
        hub_lan_srv = HubWebServer(
            ("127.0.0.1", 0),
            installer=installer,
            admin_secret=admin_token,
            dev=False,
            admin_users={"u10001", "10001"},
            trusted_proxy=False,
            state_dir=tmp_root / "hub_lan_state",
        )
        dm_backend = MockDeviceMonitorBackend(tmp_root / "dm_state")
        dm_srv = dm_mod.DeviceManagerHTTPServer(
            ("127.0.0.1", 0),
            backend=dm_backend,
            ui_dir=REPO_ROOT / "adapters" / "devicemanager" / "ui",
            dev=False,
            user_id="u10001",
            admin_users={"u10001", "10001"},
            trusted_proxy=True,
            proxy_token=proxy_token,
            require_account_header=True,
        )

        # 7 live first-party M5c backends serving real adapters/<id>/ui closures
        def fake_docker_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            verb = argv[1] if len(argv) > 1 else ""
            if verb == "pull":
                time.sleep(0.2)
                return 0, "", ""
            if verb == "ps":
                rows = [
                    {
                        "ID": "99aa88bb77cc66dd",
                        "Names": "miot_central",
                        "Image": "registry.mi.com/nas/miot-central:2.4.1",
                        "State": "running",
                        "Status": "Up 12 days",
                        "Ports": "host",
                    },
                    {
                        "ID": "1122334455667788",
                        "Names": "jellyfin-hw",
                        "Image": "jellyfin/jellyfin:10.9.11",
                        "State": "running",
                        "Status": "Up 2 days",
                        "Ports": "0.0.0.0:8096->8096/tcp",
                    },
                    {
                        "ID": "2233445566778899",
                        "Names": "immich-server",
                        "Image": "ghcr.io/immich-app/immich-server:v1.119.0",
                        "State": "exited",
                        "Status": "Exited (0) 3 hours ago",
                        "Ports": "",
                    },
                ]
                return 0, "\n".join(json.dumps(r) for r in rows) + "\n", ""
            if verb == "stats":
                rows = [
                    {"Name": "miot_central", "CPUPerc": "0.85%", "MemUsage": "84MiB / 3.73GiB"},
                    {"Name": "jellyfin-hw", "CPUPerc": "4.20%", "MemUsage": "412MiB / 3.73GiB"},
                ]
                return 0, "\n".join(json.dumps(r) for r in rows) + "\n", ""
            if verb == "inspect":
                return (
                    0,
                    "99aa88bb77cc66dd|always\n1122334455667788|unless-stopped\n2233445566778899|on-failure\n",
                    "",
                )
            if verb == "images":
                imgs = [
                    {
                        "ID": "sha256:aaaa111122223333",
                        "Repository": "jellyfin/jellyfin",
                        "Tag": "10.9.11",
                        "Size": "1.06GB",
                        "CreatedAt": "2026-11-05 10:00:00 +0000 UTC",
                    },
                    {
                        "ID": "sha256:bbbb444455556666",
                        "Repository": "vaultwarden/server",
                        "Tag": "1.32.0",
                        "Size": "210MB",
                        "CreatedAt": "2026-11-01 08:00:00 +0000 UTC",
                    },
                ]
                return 0, "\n".join(json.dumps(i) for i in imgs) + "\n", ""
            return 0, "", ""

        dk_backend = DockerCtlBackend(
            state_dir=tmp_root / "dk_state",
            compose_dir=tmp_root / "dk_compose",
            pool_mount=pool_mount,
            owner_id="u10001",
            cmd_runner=fake_docker_runner,
            http_long_op_wait_sec=0,
        )
        dk_srv = DockerCtlHTTPServer(
            ("127.0.0.1", 0),
            backend=dk_backend,
            ui_dir=REPO_ROOT / "adapters" / "dockerctl" / "ui",
            user_id="u10001",
            admin_users={"u10001", "10001"},
            dev=False,
            trusted_proxy=True,
            proxy_token=proxy_token,
            require_account_header=True,
        )

        pcb_backend = PcBackupBackend(
            state_dir=tmp_root / "pcb_state",
            pool_mount=pool_mount,
            owner_id="u10001",
        )
        pcb_backend.create_job(
            pc_name="Studio-Workstation",
            source_path=r"D:\Workspace\StudioProjects",
            nas_target_path="/nas/pool0/u10001/data/WorkArchive",
            schedule="6h",
        )
        pcb_srv = PcBackupHTTPServer(
            ("127.0.0.1", 0),
            backend=pcb_backend,
            ui_dir=REPO_ROOT / "adapters" / "pcbackup" / "ui",
            user_id="u10001",
            admin_users={"u10001", "10001"},
            dev=False,
            trusted_proxy=True,
            proxy_token=proxy_token,
            require_account_header=True,
        )

        def fake_rclone_runner(
            _bin: str,
            args: list[str],
            *,
            dav_url: str,
            username: str,
            password: str,
            timeout_sec: float = 60.0,
        ) -> tuple[int, str, str]:
            if args and args[0] == "lsjson":
                if dav_url.rstrip("/").endswith("/second"):
                    return 0, json.dumps([{"Name": "SecondHome", "IsDir": True}]), ""
                return (
                    0,
                    json.dumps([{"Name": "Backup", "IsDir": True}, {"Name": "Archive", "IsDir": True}]),
                    "",
                )
            return 0, "", ""

        wd_backend = WebdavBackend(
            state_dir=tmp_root / "wd_state",
            pool_mount=pool_mount,
            owner_id="u10001",
            rclone_runner=fake_rclone_runner,
        )
        wd_conn = wd_backend.upsert_connection(
            name="家庭异地备份盘",
            url="http://192.168.31.200:5005/dav",
            username="backup_admin",
            password="walkthrough-dav-password",
        )
        second_dav = wd_backend.upsert_connection(
            name="Second DAV", url=wd_conn["url"] + "/second", username="backup_admin", password="test",
        )
        wd_backend.create_task(
            name="家庭相册异地备份",
            direction="upload",
            connection_id=wd_conn["id"],
            nas_path="/nas/pool0/u10001/data/Photos",
            remote_path="/Backup",
            schedule="6h",
        )
        wd_srv = WebdavHTTPServer(
            ("127.0.0.1", 0),
            backend=wd_backend,
            ui_dir=REPO_ROOT / "adapters" / "webdav" / "ui",
            user_id="u10001",
            admin_users={"u10001", "10001"},
            dev=False,
            trusted_proxy=True,
            proxy_token=proxy_token,
            require_account_header=True,
        )

        qb_backend = DownloadBackend(
            provider_id="qbittorrent",
            state_dir=tmp_root / "qb_state",
            pool_mount=pool_mount,
            owner_id="u10001",
            driver=WalkthroughDownloadDriver(),
        )
        qb_backend.create_task(
            source_uri="magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Ubuntu-24.04.2-live-server-arm64.iso",
            save_path="/nas/pool0/u10001/data/MediaLibrary",
        )
        qb_srv = DownloadHTTPServer(
            ("127.0.0.1", 0),
            backend=qb_backend,
            ui_dir=REPO_ROOT / "adapters" / "qbittorrent" / "ui",
            user_id="u10001",
            admin_users={"u10001", "10001"},
            dev=False,
            trusted_proxy=True,
            proxy_token=proxy_token,
            require_account_header=True,
        )

        mx_backend = DownloadBackend(
            provider_id="motrix",
            state_dir=tmp_root / "mx_state",
            pool_mount=pool_mount,
            owner_id="u10001",
            driver=WalkthroughDownloadDriver(),
        )
        mx_backend.create_task(
            source_uri="magnet:?xt=urn:btih:9b1e40c21b3e7741a9c0021b88f1e45d9910a2c2&dn=Debian-13-Trixie-arm64-netinst.iso",
            save_path="/nas/pool0/u10001/data/WorkArchive",
        )
        mx_srv = DownloadHTTPServer(
            ("127.0.0.1", 0),
            backend=mx_backend,
            ui_dir=REPO_ROOT / "adapters" / "motrix" / "ui",
            user_id="u10001",
            admin_users={"u10001", "10001"},
            dev=False,
            trusted_proxy=True,
            proxy_token=proxy_token,
            require_account_header=True,
        )

        gw_115 = WalkthroughCloudGateway("115sync")
        cs115_backend = CloudSyncBackend(
            provider_id="115sync",
            state_dir=tmp_root / "115_state",
            pool_mount=pool_mount,
            owner_id="u10001",
            gateway=gw_115,
        )
        cs115_srv = CloudSyncHTTPServer(
            ("127.0.0.1", 0),
            backend=cs115_backend,
            ui_dir=REPO_ROOT / "adapters" / "115sync" / "ui",
            user_id="u10001",
            admin_users={"u10001", "10001"},
            dev=False,
            trusted_proxy=True,
            proxy_token=proxy_token,
            require_account_header=True,
        )

        gw_ali = WalkthroughCloudGateway("aliyundrivesync")
        ali_backend = CloudSyncBackend(
            provider_id="aliyundrivesync",
            state_dir=tmp_root / "ali_state",
            pool_mount=pool_mount,
            owner_id="u10001",
            gateway=gw_ali,
        )
        ali_backend.verify_and_save_app_id("aliyun-open-992031")
        gw_ali.next_poll_result = {
            "status": "authorized",
            "accountId": "ali-acct-main",
            "accountName": "小米家庭云盘 (186****0921)",
            "quotaUsedText": "1.46 TB",
            "quotaTotalText": "8.00 TB",
            "accessToken": "walkthrough-ali-access",
            "refreshToken": "walkthrough-ali-refresh",
        }
        ali_backend.poll_qr_session()
        ali_backend.create_task(
            name="阿里云盘相册增量备份",
            direction="upload",
            nas_path="/nas/pool0/u10001/data/Photos",
            cloud_path="/Backup/MiNAS_Photos",
        )
        ali_srv = CloudSyncHTTPServer(
            ("127.0.0.1", 0),
            backend=ali_backend,
            ui_dir=REPO_ROOT / "adapters" / "aliyundrivesync" / "ui",
            user_id="u10001",
            admin_users={"u10001", "10001"},
            dev=False,
            trusted_proxy=True,
            proxy_token=proxy_token,
            require_account_header=True,
        )

        gateway_srv = AppGatewayServer(
            hub_port=hub_app_srv.server_port,
            plugin_ports={
                "devicemanager": dm_srv.server_port,
                "dockerctl": dk_srv.server_port,
                "pcbackup": pcb_srv.server_port,
                "webdav": wd_srv.server_port,
                "qbittorrent": qb_srv.server_port,
                "motrix": mx_srv.server_port,
                "115sync": cs115_srv.server_port,
                "aliyundrivesync": ali_srv.server_port,
            },
            proxy_token=proxy_token,
        )

        servers = [
            hub_app_srv,
            hub_lan_srv,
            dm_srv,
            dk_srv,
            pcb_srv,
            wd_srv,
            qb_srv,
            mx_srv,
            cs115_srv,
            ali_srv,
            gateway_srv,
        ]
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
        for t in threads:
            t.start()

        # Launch headless Chromium with `--remote-debugging-port=0` (OS-assigned race-free port via DevToolsActivePort)
        def launch_headless_browser(attempt_idx: int) -> tuple[subprocess.Popen[bytes], str]:
            user_data_dir = tmp_root / f"chrome-profile-{attempt_idx}"
            user_data_dir.mkdir(parents=True, exist_ok=True)
            active_port_file = user_data_dir / "DevToolsActivePort"
            chrome_cmd = [
                chrome_bin,
                "--headless=new",
                "--remote-debugging-port=0",
                "--remote-allow-origins=*",
                f"--user-data-dir={user_data_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--disable-dev-shm-usage",
                "--disable-component-update",
                "--password-store=basic",
                "--use-mock-keychain",
                "--disable-sync",
                "--disable-extensions",
                "--disable-gpu",
                "--no-sandbox",
                "--hide-scrollbars",
                "about:blank",
            ]
            child = subprocess.Popen(
                chrome_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline_boot = time.time() + 45.0
            cdp_port: int | None = None
            while time.time() < deadline_boot:
                if child.poll() is not None:
                    break
                if cdp_port is None and active_port_file.is_file():
                    try:
                        lines = active_port_file.read_text(encoding="utf-8").splitlines()
                        if lines and lines[0].strip().isdigit():
                            cdp_port = int(lines[0].strip())
                    except OSError:
                        pass
                if cdp_port is not None:
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=2.0) as r:
                            targets = json.loads(r.read().decode("utf-8"))
                            page_targets = [
                                t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
                            ]
                            if page_targets:
                                return child, str(page_targets[0]["webSocketDebuggerUrl"])
                    except Exception:
                        pass
                time.sleep(0.2)
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
            return child, ""

        proc: subprocess.Popen[bytes] | None = None
        ws_url = ""
        for attempt in range(2):
            proc, ws_url = launch_headless_browser(attempt)
            if ws_url:
                break
        if not ws_url or proc is None:
            for s in servers:
                s.shutdown()
                s.server_close()
            raise RuntimeError("Timed out waiting for headless Chromium CDP target")

        captures: list[dict[str, Any]] = []
        cdp: CDPClient | None = None
        try:
            cdp = CDPClient(ws_url)
            cdp.call("Page.enable")
            cdp.call("Runtime.enable")
            cdp.call("DOM.enable")

            gw_port = gateway_srv.server_port
            lan_port = hub_lan_srv.server_port

            current_target_width = 1280

            def set_env(width: int, height: int, dpr: float, mobile: bool, theme: str) -> None:
                nonlocal current_target_width
                current_target_width = width
                assert cdp is not None
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {
                        "width": width,
                        "height": height,
                        "deviceScaleFactor": dpr,
                        "mobile": mobile,
                        "screenWidth": width,
                        "screenHeight": height,
                    },
                )
                cdp.call(
                    "Emulation.setTouchEmulationEnabled",
                    {"enabled": True, "maxTouchPoints": 5} if mobile else {"enabled": False},
                )
                cdp.call(
                    "Emulation.setEmulatedMedia",
                    {
                        "features": [
                            {"name": "prefers-color-scheme", "value": theme},
                        ]
                    },
                )

            def set_theme_in_page(theme: str) -> None:
                assert cdp is not None
                cdp.eval_js(
                    f"""(() => {{
                      try {{ localStorage.setItem('xiaomi_nas_ui_theme', {json.dumps(theme)}); }} catch (e) {{}}
                      document.documentElement.setAttribute('data-theme', {json.dumps(theme)});
                      try {{
                        window.dispatchEvent(new CustomEvent('hg-theme-change', {{ detail: {{ mode: {json.dumps(theme)} }} }}));
                      }} catch (e) {{}}
                      const mpv = document.getElementById('managedPluginView');
                      if (mpv) {{
                        mpv.setAttribute('data-theme', {json.dumps(theme)});
                        if (mpv.shadowRoot) {{
                          const shell = mpv.shadowRoot.querySelector('.dm-shell');
                          if (shell) shell.setAttribute('data-theme', {json.dumps(theme)});
                        }}
                      }}
                    }})()"""
                )
                time.sleep(0.18)

            def snap(name: str, env_id: str, full_page: bool = False) -> dict[str, Any]:
                assert cdp is not None
                png_path = output_dir / f"{name}.png"
                cdp.screenshot(png_path, full_page=full_page)
                probe = cdp.eval_js(AUDIT_PROBE_JS)
                probe["requestedWidth"] = current_target_width
                probe["viewportExpandedPx"] = max(0, int(probe["innerWidth"]) - current_target_width)
                probe["horizontalOverflowPx"] = max(
                    int(probe["horizontalOverflowPx"]),
                    int(probe["viewportExpandedPx"]),
                )
                rec = {
                    "name": name,
                    "environment": env_id,
                    "screenshot": str(png_path),
                    "audit": probe,
                }
                captures.append(rec)
                return rec

            def navigate_and_wait(url: str, wait_selector: str = ".hg-topbar") -> None:
                assert cdp is not None
                cdp.call("Page.navigate", {"url": url})
                wait_until(
                    f"document.readyState === 'complete' && Boolean(document.querySelector({json.dumps(wait_selector)}))"
                )
                time.sleep(0.25)

            def wait_until(predicate_js: str, timeout_sec: float = 12.0) -> bool:
                deadline_w = time.time() + timeout_sec
                while time.time() < deadline_w:
                    if cdp.eval_js(predicate_js):
                        return True
                    time.sleep(0.15)
                raise TimeoutError(f"Walkthrough did not reach {predicate_js}")

            def app_gw_url(plugin_id: str) -> str:
                return f"http://127.0.0.1:{gw_port}/plugin/10001/pluginhub/apps/{plugin_id}/index.html"

            # =================================================================
            # ENV 1: PC Xiaomi NAS App Container (/C:/plugin/... + 20px host font + Shadow DOM)
            # =================================================================
            set_env(1280, 800, 1.25, False, "light")
            pc_app_url = f"http://127.0.0.1:{gw_port}/C:/plugin/10001/pluginhub/index.html"
            navigate_and_wait(pc_app_url, "#pluginGrid")
            # Inject hostile 20px root font-size on host <html> to verify rem pollution isolation!
            cdp.eval_js("document.documentElement.style.fontSize = '20px';")
            set_theme_in_page("light")
            snap("01_pc_app_hub_light", "pc_xiaomi_app", full_page=True)

            # Type in search box using real CDP text insertion so React's clear button mounts!
            cdp.eval_js("document.querySelector('.hg-search-input')?.focus()")
            cdp.call("Input.insertText", {"text": "Docker"})
            time.sleep(0.2)
            snap("02_pc_app_search_inner_clear_light", "pc_xiaomi_app")

            # Clear search, switch to dark theme, open Uninstall 3-zone Modal
            cdp.eval_js("document.querySelector('.hg-search-clear')?.click()")
            set_theme_in_page("dark")
            snap("03_pc_app_hub_dark", "pc_xiaomi_app", full_page=True)
            cdp.eval_js("document.getElementById('hg-uninstall-trigger-dockerctl')?.click()")
            time.sleep(0.22)
            snap("04_pc_app_uninstall_modal_dark", "pc_xiaomi_app")
            # Test Escape closes modal cleanly
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            time.sleep(0.15)

            # Open Device Manager inside `#managedPluginView` Shadow DOM (simulating App embedded sub-plugin)
            dm_backend.emergency_ups = False
            cdp.eval_js(
                """(() => {
                  const btn = document.querySelector('.hg-plugin-card[data-plugin-id="devicemanager"] .hg-btn-open-main');
                  if (btn) btn.click();
                })()"""
            )
            deadline_dm = time.time() + 10.0
            while time.time() < deadline_dm:
                mounted = cdp.eval_js(
                    """(() => {
                      const mpv = document.getElementById('managedPluginView');
                      if (!mpv || mpv.hidden || !mpv.shadowRoot) return false;
                      const txt = mpv.shadowRoot.querySelector('#drivesList')?.textContent || '';
                      return txt.includes('WDC');
                    })()"""
                )
                if mounted:
                    break
                time.sleep(0.2)
            set_theme_in_page("light")
            # Pin rightmost point on InteractiveChart to verify edge readout inside recessed canvas
            cdp.eval_js(
                """(() => {
                  const mpv = document.getElementById('managedPluginView');
                  const svg = mpv?.shadowRoot?.querySelector('.hg-chart-svg');
                  if (!svg) return;
                  const r = svg.getBoundingClientRect();
                  svg.dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: r.right - 4, clientY: r.top + r.height / 2 }));
                })()"""
            )
            time.sleep(0.2)
            snap("05_pc_app_shadow_dm_normal_light", "pc_xiaomi_app", full_page=True)

            # Trigger UPS battery countdown top-promotion & refresh inside Shadow DOM
            dm_backend.emergency_ups = True
            cdp.eval_js(
                """(() => {
                  const mpv = document.getElementById('managedPluginView');
                  mpv?.shadowRoot?.getElementById('refreshBtn')?.click();
                })()"""
            )
            time.sleep(0.35)
            set_theme_in_page("dark")
            snap("06_pc_app_shadow_dm_ups_emergency_dark", "pc_xiaomi_app", full_page=True)

            # Return to market from Shadow DOM
            cdp.eval_js(
                """(() => {
                  const mpv = document.getElementById('managedPluginView');
                  mpv?.shadowRoot?.getElementById('returnToMarket')?.click();
                })()"""
            )
            wait_until("Boolean(document.getElementById('managedPluginView')?.hidden && !document.getElementById('marketView')?.hidden)", 5.0)

            # Open real built `dockerctl` closure inside `#managedPluginView` iframe, verify single topbar & return bridge
            set_theme_in_page("light")
            cdp.eval_js(
                """(() => {
                  const btn = document.querySelector('.hg-plugin-card[data-plugin-id="dockerctl"] .hg-btn-open-main');
                  if (btn) btn.click();
                })()"""
            )
            iframe_docker_ready = wait_until(
                """(() => {
                  const mpv = document.getElementById('managedPluginView');
                  if (!mpv || mpv.hidden || !mpv.shadowRoot) return false;
                  const f = mpv.shadowRoot.querySelector('iframe.managed-plugin-frame');
                  try {
                    const doc = f && f.contentDocument;
                    return Boolean(doc && doc.querySelector('[data-testid="docker-restart-picker-jellyfin-hw-trigger"]'));
                  } catch (e) { return false; }
                })()""",
                12.0,
            )
            iframe_single_topbar = bool(
                iframe_docker_ready
                and cdp.eval_js(
                    """(() => {
                      const bar = document.getElementById('managedPluginView')?.shadowRoot?.querySelector('.managed-plugin-bar');
                      return Boolean(bar && bar.hidden && getComputedStyle(bar).display === 'none');
                    })()"""
                )
            )
            time.sleep(0.2)
            snap("06b_pc_app_iframe_dockerctl_light", "pc_xiaomi_app")

            cdp.eval_js(
                """(() => {
                  const f = document.getElementById('managedPluginView')?.shadowRoot?.querySelector('iframe.managed-plugin-frame');
                  f?.contentDocument?.querySelector('[data-return-to-market]')?.click();
                })()"""
            )
            iframe_return_closed = wait_until(
                "Boolean(document.getElementById('managedPluginView')?.hidden && !document.getElementById('marketView')?.hidden)",
                6.0,
            )

            # =================================================================
            # ENV 2: Mobile Xiaomi NAS App WebView (390x844 & 360x780 narrow floor)
            # =================================================================
            set_env(360, 780, 3.0, True, "light")
            mobile_app_url = f"http://127.0.0.1:{gw_port}/plugin/10001/pluginhub/index.html"
            navigate_and_wait(mobile_app_url, "#pluginGrid")
            set_theme_in_page("light")
            snap("07_mobile_app_360_hub_light", "mobile_xiaomi_app", full_page=True)

            set_env(390, 844, 3.0, True, "dark")
            # Open Device Manager standalone via App gateway on mobile 390x844 (with UPS battery countdown active!)
            dm_mobile_url = f"http://127.0.0.1:{gw_port}/plugin/10001/pluginhub/apps/devicemanager/index.html"
            navigate_and_wait(dm_mobile_url, "#drivesList")
            time.sleep(0.35)
            set_theme_in_page("dark")
            snap("08_mobile_app_390_dm_ups_dark", "mobile_xiaomi_app", full_page=True)
            cdp.eval_js("document.getElementById('returnToMarket').click()")
            wait_until("location.pathname === '/plugin/10001/pluginhub/' && Boolean(document.getElementById('pluginGrid'))")

            # =================================================================
            # ENV 3: Desktop Chromium LAN Direct (1440x900: Login + Fallback + Independent Workbenches)
            # =================================================================
            set_env(1440, 900, 1.0, False, "light")
            lan_url = f"http://127.0.0.1:{lan_port}/"
            navigate_and_wait(lan_url, ".hg-lan-auth-card")
            set_theme_in_page("light")
            snap("09_desktop_chromium_lan_login_light", "desktop_chromium")

            # Authenticate via LAN Admin form using real CDP focus + insertText
            cdp.eval_js(
                """(() => {
                  const u = document.getElementById('lan-user-id');
                  if (u) { u.focus(); u.select(); }
                })()"""
            )
            cdp.call("Input.insertText", {"text": "u10001"})
            cdp.eval_js("document.getElementById('lan-admin-token')?.focus()")
            cdp.call("Input.insertText", {"text": admin_token})
            cdp.eval_js("document.querySelector('.hg-lan-auth-card form button[type=\"submit\"]')?.click()")
            deadline_login = time.time() + 10.0
            while time.time() < deadline_login:
                if cdp.eval_js("Boolean(document.getElementById('pluginGrid'))"):
                    break
                time.sleep(0.2)
            time.sleep(0.2)
            # Also verify `no-backdrop-blur` fallback class visual fidelity
            cdp.eval_js("document.documentElement.classList.add('no-backdrop-blur');")
            snap("10_desktop_chromium_no_blur_fallback_light", "desktop_chromium")
            cdp.eval_js("document.documentElement.classList.remove('no-backdrop-blur');")

            # Standalone real live Docker workbench (`adapters/dockerctl/ui`)
            navigate_and_wait(app_gw_url("dockerctl"), "[data-testid='docker-restart-picker-jellyfin-hw-trigger']")
            set_theme_in_page("light")
            cdp.eval_js("document.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-trigger\"]')?.click()")
            time.sleep(0.2)
            snap("11_desktop_chromium_docker_popover_light", "desktop_chromium", full_page=True)
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            time.sleep(0.15)
            cdp.eval_js("document.querySelector('[data-testid=\"docker-tab-images\"]')?.click()")
            time.sleep(0.18)
            snap("11b_desktop_chromium_docker_images_light", "desktop_chromium")
            cdp.eval_js("document.querySelector('[data-testid=\"docker-images-view\"] input').focus()")
            cdp.call("Input.insertText", {"text": "example/walkthrough:latest"})
            cdp.eval_js("document.querySelector('[data-testid=\"docker-images-view\"] .hg-folder-new-row button').click()")
            wait_until("document.querySelector('[data-testid=\"docker-status-notice\"]')?.textContent.includes('已完成镜像拉取：example/walkthrough:latest')")

            # Standalone real live PC Backup workbench (`adapters/pcbackup/ui`)
            navigate_and_wait(app_gw_url("pcbackup"), "[data-testid='pcbackup-jobs-list'] .hg-dm-drive-card")
            set_theme_in_page("light")
            snap("12_desktop_chromium_pcbackup_light", "desktop_chromium", full_page=True)

            # Standalone real live WebDAV workbench (`adapters/webdav/ui`) -> New Task Modal -> nested FolderBrowserModal
            navigate_and_wait(app_gw_url("webdav"), "[data-testid='webdav-saved-tasks'] [data-testid^='webdav-task-row-']")
            set_theme_in_page("light")
            cdp.eval_js("document.getElementById('webdav-open-task-modal-btn')?.click()")
            wait_until("Boolean(document.querySelector('[data-testid=\"webdav-task-modal\"]'))", 5.0)
            cdp.eval_js("document.getElementById('webdav-select-nas-dir-btn')?.click()")
            wait_until("Boolean(document.querySelector('[data-testid=\"folder-browser-dialog\"] [role=\"option\"]'))", 6.0)
            snap("13_desktop_chromium_webdav_nested_modal_light", "desktop_chromium")
            # Verify single Escape closes ONLY top FolderBrowserModal while keeping WebDAV task modal open!
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            time.sleep(0.18)
            nested_escape_ok = cdp.eval_js(
                "Boolean(document.querySelector('[data-testid=\"webdav-task-modal\"]') && !document.querySelector('[data-testid=\"folder-browser-dialog\"]'))"
            )
            # Deliver a completed mkdir response only after the user switches remote connections.
            cdp.eval_js("""(() => {
                const fetch = window.fetch.bind(window);
                window.fetch = async (...args) => {
                    const response = await fetch(...args);
                    if (String(args[0]).endsWith('/api/directories/mkdir') && response.ok) {
                        await new Promise(resolve => { window.finishOldMkdir = resolve; });
                    }
                    return response;
                };
            })()""")
            cdp.eval_js("document.querySelector('[data-testid=\"webdav-connection-picker-trigger\"]').click()")
            cdp.eval_js(f"""document.querySelector('[data-testid="webdav-connection-picker-option-{wd_conn["id"]}"]').click()""")
            cdp.eval_js("document.getElementById('webdav-select-remote-dir-btn').click()")
            wait_until("Boolean(document.querySelector('[data-testid=\"folder-item-/Backup\"]'))")
            cdp.eval_js("document.querySelector('[data-testid=\"folder-item-/Backup\"]').click()")
            cdp.eval_js("document.querySelector('.hg-folder-new-input').focus()")
            cdp.call("Input.insertText", {"text": "only-on-first"})
            cdp.eval_js("document.querySelector('[data-testid=\"folder-browser-dialog\"] .hg-folder-new-row button').click()")
            wait_until("typeof window.finishOldMkdir === 'function'")
            cdp.eval_js("document.querySelector('[data-testid=\"folder-browser-cancel\"]').click()")
            cdp.eval_js("document.querySelector('[data-testid=\"webdav-connection-picker-trigger\"]').click()")
            cdp.eval_js(f"""document.querySelector('[data-testid="webdav-connection-picker-option-{second_dav["id"]}"]').click()""")
            cdp.eval_js("document.getElementById('webdav-select-remote-dir-btn').click()")
            wait_until("Boolean(document.querySelector('[data-testid=\"folder-item-/SecondHome\"]'))")
            cdp.eval_js("window.finishOldMkdir(); new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))", await_promise=True)
            if cdp.eval_js("Boolean(document.querySelector('[data-testid=\"folder-item-/Backup/only-on-first\"]'))"):
                raise AssertionError("The previous WebDAV connection populated the current directory picker")
            cdp.eval_js("document.querySelector('[data-testid=\"folder-browser-cancel\"]').click()")
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            time.sleep(0.15)

            # Standalone real live qBittorrent Download workbench (`adapters/qbittorrent/ui`) in Dark Mode
            navigate_and_wait(app_gw_url("qbittorrent"), "[data-testid='download-task-list'] .hg-dm-drive-card")
            set_theme_in_page("dark")
            snap("14_desktop_chromium_download_dark", "desktop_chromium", full_page=True)
            cdp.eval_js("document.getElementById('download-open-new-task-btn')?.click()")
            wait_until("Boolean(document.querySelector('[data-testid=\"download-new-task-modal\"]'))", 5.0)
            snap("14b_desktop_chromium_download_modal_dark", "desktop_chromium")
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            time.sleep(0.15)

            # Standalone real live Motrix Download workbench (`adapters/motrix/ui`) in Light Mode
            navigate_and_wait(app_gw_url("motrix"), "[data-testid='download-task-list'] .hg-dm-drive-card")
            set_theme_in_page("light")
            snap("14c_desktop_chromium_motrix_live_light", "desktop_chromium", full_page=True)

            # Standalone real live 115sync CloudSync workbench (`adapters/115sync/ui`) in Dark Mode
            navigate_and_wait(app_gw_url("115sync"), "[data-testid='cloudsync-appid-input']")
            set_theme_in_page("dark")
            cdp.eval_js("document.querySelector('[data-testid=\"cloudsync-appid-input\"]')?.focus()")
            cdp.call("Input.insertText", {"text": "115-open-884210"})
            time.sleep(0.15)
            cdp.eval_js("document.querySelector('[data-testid=\"cloudsync-verify-continue-btn\"]')?.click()")
            wait_until("Boolean(document.querySelector('[data-testid=\"cloudsync-qr-quiet-box\"] svg path'))", 6.0)
            snap("15_desktop_chromium_cloudsync_qr_dark", "desktop_chromium", full_page=True)

            # Authorize live 115sync QR session, create live task, then open dual-level wipe logout modal
            gw_115.next_poll_result = {
                "status": "authorized",
                "accountId": "115-acct-main",
                "accountName": "极客家庭主账号 (138****6620)",
                "quotaUsedText": "3.82 TB",
                "quotaTotalText": "15.00 TB",
                "accessToken": "walkthrough-115-access",
                "refreshToken": "walkthrough-115-refresh",
            }
            cdp.eval_js("document.querySelector('[data-testid=\"cloudsync-qr-poll-btn\"]')?.click()")
            wait_until("Boolean(document.querySelector('[data-testid=\"cloudsync-connected-badge\"]'))", 6.0)
            cdp.eval_js("document.getElementById('cloudsync-open-new-task-btn')?.click()")
            wait_until("Boolean(document.querySelector('[data-testid=\"cloudsync-new-task-modal\"]'))", 5.0)
            snap("15b_desktop_chromium_cloudsync_task_modal_dark", "desktop_chromium")
            cdp.eval_js("document.getElementById('cloudsync-new-task-cloud-path')?.focus()")
            cdp.call("Input.insertText", {"text": "/Backup/MiNAS_Photos"})
            time.sleep(0.15)
            cdp.eval_js("document.querySelector('[data-testid=\"cloudsync-save-task-btn\"]')?.click()")
            wait_until("Boolean(document.querySelector('[data-testid=\"cloudsync-account-task-list\"] .hg-dm-drive-card'))", 6.0)
            cdp.eval_js("document.getElementById('cloudsync-open-logout-modal-btn')?.click()")
            wait_until("Boolean(document.querySelector('[data-testid=\"cloudsync-logout-wipe-checkbox\"]'))", 5.0)
            cdp.eval_js("document.querySelector('[data-testid=\"cloudsync-logout-wipe-checkbox\"]')?.click()")
            time.sleep(0.2)
            snap("16_desktop_chromium_cloudsync_logout_wipe_dark", "desktop_chromium")
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            time.sleep(0.15)

            # Standalone real live AliyundriveSync workbench (`adapters/aliyundrivesync/ui`)
            navigate_and_wait(app_gw_url("aliyundrivesync"), "[data-testid='cloudsync-account-task-list'] .hg-dm-drive-card")
            set_theme_in_page("light")
            snap("16b_desktop_chromium_aliyundrivesync_live_light", "desktop_chromium", full_page=True)

            # =================================================================
            # ENV 4: Mobile Chromium Browser (390x844: Wheel Picker, Dual-Line Sheet, Mobile PCBackup)
            # =================================================================
            set_env(390, 844, 3.0, True, "light")
            navigate_and_wait(app_gw_url("dockerctl"), "[data-testid='docker-tab-images']")
            set_theme_in_page("light")

            # Switch to Images tab & Open Mobile Category II 5-row Wheel Picker (Docker image sort)
            cdp.eval_js("document.querySelector('[data-testid=\"docker-tab-images\"]')?.click()")
            time.sleep(0.2)
            cdp.eval_js("document.querySelector('[data-testid=\"docker-image-sort-picker-trigger\"]')?.click()")
            time.sleep(0.25)
            snap("17_mobile_chromium_wheel_picker_light", "mobile_chromium")
            cdp.eval_js("document.querySelector('[data-testid=\"docker-image-sort-picker-sheet-cancel\"]')?.click()")
            time.sleep(0.18)

            # Switch back to Containers tab & Open Mobile Category III Dual-Line Bottom Sheet (Docker restart policy)
            cdp.eval_js("document.querySelector('[data-testid=\"docker-tab-containers\"]')?.click()")
            time.sleep(0.2)
            set_theme_in_page("dark")
            cdp.eval_js("document.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-trigger\"]')?.click()")
            time.sleep(0.25)
            snap("18_mobile_chromium_dualline_sheet_dark", "mobile_chromium")
            cdp.eval_js("document.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-sheet-cancel\"]')?.click()")
            time.sleep(0.18)

            # Mobile PC Backup workbench (verify cross-device guidance banner instead of desktop folder picker)
            navigate_and_wait(app_gw_url("pcbackup"), "[data-testid='pcbackup-jobs-list'] .hg-dm-drive-card")
            set_theme_in_page("light")
            snap("19_mobile_chromium_pcbackup_guidance_light", "mobile_chromium", full_page=True)

            inner_check_failures = validate_expected_inner_checks(captures)
            summary = {
                "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "chromeBinary": chrome_bin,
                "captureCount": len(captures),
                "iframeSingleTopbarVerified": bool(iframe_single_topbar),
                "iframeM5cReturnClosed": bool(iframe_return_closed),
                "nestedEscapeSingleLayerDismissal": bool(nested_escape_ok),
                "consoleErrors": cdp.console_errors,
                "pageErrors": cdp.page_errors,
                "innerCheckFailures": inner_check_failures,
                "captures": captures,
            }
            (output_dir / "summary.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return summary
        finally:
            if cdp is not None:
                cdp.close()
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            for s in servers:
                s.shutdown()
                s.server_close()


def validate_expected_inner_checks(captures: list[dict[str, Any]]) -> list[str]:
    """Assert required inner-control geometry probes are present and valid (never treating missing probes as pass)."""
    by_name = {str(c.get("name") or ""): c for c in captures if isinstance(c, dict)}
    failures: list[str] = []

    def get_inner(screen_name: str) -> dict[str, Any] | None:
        cap = by_name.get(screen_name)
        if not isinstance(cap, dict):
            failures.append(f"{screen_name}: capture missing")
            return None
        audit = cap.get("audit")
        inner = audit.get("innerChecks") if isinstance(audit, dict) else None
        if not isinstance(inner, dict):
            failures.append(f"{screen_name}: innerChecks missing")
            return None
        return inner

    # 1. Search clear button inside search input box
    s_inner = get_inner("02_pc_app_search_inner_clear_light")
    if s_inner is not None:
        sc = s_inner.get("searchClearInside")
        if not isinstance(sc, dict):
            failures.append("02_pc_app_search_inner_clear_light: missing searchClearInside probe")
        else:
            if not sc.get("withinHorizontalBounds") or not sc.get("withinVerticalBounds"):
                failures.append(f"02_pc_app_search_inner_clear_light: search clear outside input bounds ({sc})")
            if float(sc.get("centerDeltaY", 999.0)) > 4.0:
                failures.append(f"02_pc_app_search_inner_clear_light: search clear misaligned vertically ({sc})")

    # 2. Device Manager UPS toggle track/thumb + interactive chart recessed well across PC Shadow DOM & Mobile
    for dm_screen in (
        "05_pc_app_shadow_dm_normal_light",
        "06_pc_app_shadow_dm_ups_emergency_dark",
        "08_mobile_app_390_dm_ups_dark",
    ):
        dm_inner = get_inner(dm_screen)
        if dm_inner is None:
            continue
        ups = dm_inner.get("upsToggle")
        if not isinstance(ups, dict):
            failures.append(f"{dm_screen}: missing upsToggle probe")
        elif float(ups.get("trackWidth", 0)) <= 0 or float(ups.get("trackHeight", 0)) <= 0 or not ups.get("thumbFitsTrack"):
            failures.append(f"{dm_screen}: invalid upsToggle geometry ({ups})")

        cw = dm_inner.get("chartWell")
        if not isinstance(cw, dict):
            failures.append(f"{dm_screen}: missing chartWell probe")
        elif (
            int(cw.get("width", 0)) <= 0
            or int(cw.get("height", 0)) <= 0
            or not cw.get("svgFitsHorizontally")
            or not cw.get("readoutFitsHorizontally")
        ):
            failures.append(f"{dm_screen}: invalid chartWell geometry ({cw})")

    # 3. Dark-mode CloudSync QR pure #FFFFFF quiet zone
    qr_inner = get_inner("15_desktop_chromium_cloudsync_qr_dark")
    if qr_inner is not None:
        qr_bg = qr_inner.get("qrFrameBg")
        if qr_bg != "rgb(255, 255, 255)":
            failures.append(
                f"15_desktop_chromium_cloudsync_qr_dark: expected qrFrameBg rgb(255, 255, 255), got {qr_bg!r}"
            )

    # 4. Mobile 5-row wheel picker center lens & selected row alignment
    wheel_inner = get_inner("17_mobile_chromium_wheel_picker_light")
    if wheel_inner is not None:
        wheel = wheel_inner.get("wheelLensAlignment")
        if not isinstance(wheel, dict):
            failures.append("17_mobile_chromium_wheel_picker_light: missing wheelLensAlignment probe")
        else:
            delta_y = wheel.get("deltaY")
            if int(wheel.get("rowCount", 0)) != 5:
                failures.append(f"17_mobile_chromium_wheel_picker_light: expected 5 wheel rows, got {wheel}")
            if float(wheel.get("lensHeight", 0)) <= 0 or float(wheel.get("itemHeight", 0)) <= 0:
                failures.append(f"17_mobile_chromium_wheel_picker_light: zero-height wheel lens/row ({wheel})")
            if not wheel.get("lensInsideViewport"):
                failures.append(f"17_mobile_chromium_wheel_picker_light: wheel lens outside viewport ({wheel})")
            if not isinstance(delta_y, (int, float)) or float(delta_y) > 2.0:
                failures.append(
                    f"17_mobile_chromium_wheel_picker_light: wheel lens/center row deltaY {delta_y!r} > 2.0px ({wheel})"
                )

    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(tempfile.gettempdir()) / "m5d-screenshots",
        help="Directory to write screenshots and summary.json",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if any overflow, unlabeled control, console error, contrast, or inner-probe failure is detected",
    )
    args = parser.parse_args()
    summary = run_walkthrough(args.output_dir)

    total_overflows = sum(1 for c in summary["captures"] if c["audit"]["horizontalOverflowPx"] > 0)
    total_unlabeled = sum(len(c["audit"]["unlabeledControls"]) for c in summary["captures"])
    total_clipped = sum(len(c["audit"]["clippedButtons"]) for c in summary["captures"])
    total_contrast = sum(len(c["audit"]["contrastWarnings"]) for c in summary["captures"])
    inner_check_failures = list(summary.get("innerCheckFailures") or [])

    print(
        json.dumps(
            {
                "captureCount": summary["captureCount"],
                "iframeSingleTopbarVerified": summary["iframeSingleTopbarVerified"],
                "iframeM5cReturnClosed": summary["iframeM5cReturnClosed"],
                "nestedEscapeSingleLayerDismissal": summary["nestedEscapeSingleLayerDismissal"],
                "consoleErrorCount": len(summary["consoleErrors"]),
                "pageErrorCount": len(summary["pageErrors"]),
                "overflowScreens": total_overflows,
                "unlabeledControlInstances": total_unlabeled,
                "clippedButtonInstances": total_clipped,
                "contrastWarningInstances": total_contrast,
                "innerCheckFailureCount": len(inner_check_failures),
                "innerCheckFailures": inner_check_failures,
                "summaryFile": str(args.output_dir / "summary.json"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )

    if args.strict:
        if (
            not summary["iframeSingleTopbarVerified"]
            or not summary["iframeM5cReturnClosed"]
            or not summary["nestedEscapeSingleLayerDismissal"]
            or summary["consoleErrors"]
            or summary["pageErrors"]
            or total_overflows > 0
            or total_unlabeled > 0
            or total_clipped > 0
            or total_contrast > 0
            or len(inner_check_failures) > 0
        ):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
