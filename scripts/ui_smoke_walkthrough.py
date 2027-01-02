#!/usr/bin/env python3
"""Headless Chromium UI smoke walkthrough & basic a11y/geometry audit harness across 4 client modes."""

from __future__ import annotations

import argparse
import http.client
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from functools import partial
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from collections.abc import Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.chromium_cdp import CDPClient, find_chromium_binary

from hub.diagnostics import build_diagnostics_filename
from hub.installer import HubInstaller
from hub.manifest import CATEGORY_LABELS
from hub.notification_reporter import HubNotificationReporter
from hub.registry import atomic_write_json
from hub.security import DataPoolSandbox
from hub.server import COOKIE_NAME, HubWebServer
from hub.services.cloudsync_service import CloudProviderError, CloudSyncBackend, CloudSyncHTTPServer
from hub.services.dockerctl_service import DockerCtlBackend, DockerCtlHTTPServer
from hub.services.download_service import DownloadBackend, DownloadHTTPServer
from hub.services.nvr_service import ManagedNvrEngine, NvrHTTPServer, NvrMedia
from hub.services.pcbackup_service import PcBackupBackend, PcBackupHTTPServer
from hub.services.webdav_service import WebdavBackend, WebdavHTTPServer
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached

_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def _load_devicemanager_module() -> Any:
    spec = importlib.util.spec_from_file_location("ui_smoke_dm_server", REPO_ROOT / "adapters" / "devicemanager" / "runtime" / "server.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ui_smoke_dm_server"] = mod
    spec.loader.exec_module(mod)
    return mod


def build_walkthrough_fixture(root: Path) -> HubInstaller:
    priv_pem, pub_pem = root / "keys" / "repo-private.pem", root / "keys" / "repo-public.pem"
    ensure_signing_key(priv_pem, pub_pem, create=True)
    catalog_dir = root / "catalog"
    (catalog_dir / "icons").mkdir(parents=True, exist_ok=True)
    (catalog_dir / "packages").mkdir(parents=True, exist_ok=True)

    plugins = [
        ("devicemanager", "设备管家", "monitoring", "1.0.0-hub.1", 11001, 18080, "系统遥测、24h 趋势与 UPS 守护"),
        ("dockerctl", "Docker 容器管理", "container", "1.0.0-hub.1", 11003, 9302, "容器启停、镜像排序与 Compose 编排"),
        ("pcbackup", "PC 增量备份", "backup", "1.6.5-hub.1", 11004, 9303, "电脑文件夹分片断点增量备份"),
        ("qbittorrent", "qBittorrent 下载器", "download", "4.6.5-hub.1", 11005, 9304, "BT / 磁力种子高速下载与限速"),
        ("motrix", "Motrix 全能下载", "download", "0.3.30-hub.1", 11006, 18000, "HTTP / BT 多线程下载"),
        ("webdav", "WebDAV 文件桥接", "files", "1.1.0-hub.1", 11007, 9305, "HTTPS 文件共享与双向定时同步"),
        ("115sync", "115 网盘同步", "backup", "1.2.0-hub.1", 11008, 9306, "App ID 先验后存与按账号隔离同步"),
        ("aliyundrivesync", "阿里云盘同步", "backup", "1.2.0-hub.1", 11009, 9307, "OpenAPI 扫码登录与目录增量同步"),
        ("nvr", "摄像头录像", "media", "0.1.0-rc1", 11010, 18124, "管理 RTSP 摄像头、录像存储与回放"),
    ]
    pkg_entries: list[dict[str, Any]] = []
    manifests: dict[str, dict[str, Any]] = {}
    for pid, name, cat, ver, app_id, port, summary in plugins:
        icon_rel = f"icons/{pid}.png"
        icon_bytes = (REPO_ROOT / "adapters" / pid / "assets" / f"{pid}.png").read_bytes()
        (catalog_dir / icon_rel).write_bytes(icon_bytes)
        st = root / "staging" / pid
        for sub in ("runtime", "ui", "config"):
            (st / sub).mkdir(parents=True, exist_ok=True)
        (st / "runtime" / "server.py").write_text("# stub\n", encoding="utf-8")
        (st / "ui" / "index.html").write_text("<!doctype html><title>stub</title>", encoding="utf-8")
        (st / "icon").write_bytes(icon_bytes)
        (st / "config" / f"xiaomi-{pid}.service").write_text("[Unit]\nDescription=stub\n", encoding="utf-8")
        (st / "config" / f"xiaomi-{pid}.conf").write_text("# stub\n", encoding="utf-8")
        man = {"schemaVersion": 1, "id": pid, "name": name, "version": ver, "pluginId": app_id, "port": port, "firstPartySocketBridge": True, "paths": {"releaseRoot": f"/data/plugin/xiaomi-{pid}", "uiKey": pid, "iconName": f"{pid}.icon"}, "service": f"xiaomi-{pid}.service", "nginx": f"xiaomi-{pid}.conf", "healthPath": "/healthz", "registry": {"status": "running", "info": {"id": app_id, "name": name, "version": ver}, "frontend": {"title": name, "url": f"/plugin/{{uid}}/{pid}/"}}}
        manifests[pid] = man
        (st / "manifest.json").write_text(json.dumps(man, ensure_ascii=False), encoding="utf-8")
        zip_rel = f"packages/{pid}-{ver}.zip"
        zp = catalog_dir / zip_rel
        pack_deterministic_zip(st, zp)
        sign_detached(zp, priv_pem, catalog_dir / f"{zip_rel}.sig")
        pkg_entries.append({"id": pid, "name": name, "version": ver, "pluginId": app_id, "port": port, "category": cat, "summary": summary, "firstPartySocketBridge": True, "bundle": zip_rel, "signature": f"{zip_rel}.sig", "sha256": sha256_digest(zp), "size": zp.stat().st_size, "icon": icon_rel})

    cat_file = catalog_dir / "catalog.json"
    cat_file.write_text(json.dumps({"schemaVersion": 1, "name": "Xiaomi NAS Plugin Hub", "generatedAt": "2026-11-13T00:00:00Z", "categories": [{"id": k, "label": v} for k, v in CATEGORY_LABELS.items()], "packages": pkg_entries}, ensure_ascii=False), encoding="utf-8")
    sign_detached(cat_file, priv_pem, catalog_dir / "catalog.json.sig")

    nas_root = root / "nas_root"
    state_dir = nas_root / "data/plugin/plugin-hub/state"
    state_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(nas_root / "data/plugin/u10001.list", {
        "xunlei": {"status": "running", "install": True, "enable": True, "info": {"id": 1001, "name": "迅雷下载", "version": "3.18.2", "system": True}},
        "baidunetdisk": {"status": "running", "install": True, "enable": True, "info": {"id": 1002, "name": "百度网盘", "version": "2.4.0", "system": False}},
        "uninstalled_official": {"status": "not_installed", "install": False, "info": {"id": 1003, "name": "未装官方插件", "version": "1.0.0"}},
        "devicemanager": {"status": "running", "info": {"id": 11001, "name": "设备管家", "version": "1.0.0-hub.1"}},
        "dockerctl": {"status": "running", "info": {"id": 11003, "name": "Docker 容器管理", "version": "1.0.0-hub.1"}},
        "pcbackup": {"status": "running", "info": {"id": 11004, "name": "PC 增量备份", "version": "1.6.4-hub.1"}},
        "qbittorrent": {"status": "running", "info": {"id": 11005, "name": "qBittorrent 下载器", "version": "4.6.6-test.1"}},
        "motrix": {"status": "running", "info": {"id": 11006, "name": "Motrix 全能下载", "version": "0.3.30"}},
        "nvr": {"status": "running", "info": {"id": 11010, "name": "摄像头录像", "version": "0.1.0-rc1"}},
    })
    for pid, ver in (("devicemanager", "1.0.0-hub.1"), ("dockerctl", "1.0.0-hub.1"), ("pcbackup", "1.6.4-hub.1"), ("qbittorrent", "4.6.6-test.1"), ("webdav", "1.1.0-hub.1"), ("nvr", "0.1.0-rc1")):
        m = json.loads(json.dumps(manifests[pid])); m["version"] = ver
        atomic_write_json(state_dir / f"{pid}.json", {"id": pid, "managed": True, "userId": "u10001", "version": ver, "manifest": m})
    return HubInstaller(catalog_dir=catalog_dir, public_key=pub_pem, user_id="u10001", root=nas_root, execute_system=False)


class WalkthroughUps:
    def __init__(self) -> None:
        self.on_battery = False
        self.policy_enabled = True

    def snapshot(self) -> dict[str, Any]:
        active = self.on_battery and self.policy_enabled
        return {
            "sampledAtMs": int(time.time() * 1000), "sampleAgeMs": 0,
            "available": True, "state": "UPS" if self.on_battery else "ADAPTER", "health": "HEALTH",
            "connected": True, "devicePower": "sleep" if self.on_battery else "wake",
            "policyEnabled": self.policy_enabled, "shutdownAfterSec": 300,
            "timer": {"active": active, "elapsedSec": 118 if active else 0, "remainingSec": 182 if active else None,
                      "startedAt": int(time.time()) - 118 if active else None, "bootId": "rp05-boot-01"},
        }

    def watch(self, mode: str | None) -> dict[str, Any]:
        if mode == self.snapshot()["state"]:
            time.sleep(1)
        ups = self.snapshot()
        return {"ok": True, "sampledAtMs": ups["sampledAtMs"], "ups": ups}

    def set_policy(self, enabled: bool, **_kw: Any) -> dict[str, Any]:
        self.policy_enabled = enabled
        return {**self.snapshot(), "applied": True}


class MockDeviceMonitorBackend:
    def __init__(self, state_dir: Path, ups_pairing: Any) -> None:
        self.state_dir = state_dir
        state_dir.mkdir(parents=True, exist_ok=True)
        self.ups = WalkthroughUps()
        self.ups_pairing = ups_pairing
        self.high_pressure = False
        now_ms = int(time.time() * 1000)
        self.points = [{"at": now_ms - (59 - i) * 60_000, "cpuPercent": round(18.0 + (i % 12) * 3.8, 1), "memoryPercent": round(46.5 + (i % 9) * 1.7, 1), "storagePercent": 78.9, "maxTempCelsius": round(47.0 + (i % 8) * 1.4, 1), "networkBps": 16_700_000 + i * 430_000, "diskIoBps": 47_500_000 if i % 5 == 0 else 1_840_000} for i in range(60)]

    def get_live_snapshot(self) -> dict[str, Any]:
        ups = self.ups.snapshot()
        cpu_pct = 93.4 if self.high_pressure else 26.4
        mem_pct = 81.2 if self.high_pressure else 47.3
        sto_pct = 92.6 if self.high_pressure else 78.9
        return {
            "ok": True, "sampledAtMs": int(time.time() * 1000), "updatedAt": "14:28:06", "hostname": "Xiaomi-NAS-RP05", "kernel": "6.6.35-yocto-standard aarch64", "uptimeSec": 412_980,
            "cpu": {"percent": cpu_pct, "cores": 4, "load": {"load1": 3.42 if self.high_pressure else 0.68, "load5": 2.85 if self.high_pressure else 0.54, "load15": 2.10 if self.high_pressure else 0.41}, "source": "proc_stat"},
            "memory": {"totalBytes": 4_005_056_512, "usedBytes": 3_252_105_887 if self.high_pressure else 1_892_679_680, "availableBytes": 752_950_625 if self.high_pressure else 2_112_376_832, "percent": mem_pct, "swapTotalBytes": 0, "swapUsedBytes": 0},
            "storage": {"mount": "/nas/pool0", "available": True, "totalBytes": 8_001_563_222_016, "usedBytes": 7_409_447_543_587 if self.high_pressure else 6_313_233_382_170, "freeBytes": 592_115_678_429 if self.high_pressure else 1_688_329_839_846, "percent": sto_pct},
            "network": {"interfaces": ["eth0"], "rxBps": 42_865_152, "txBps": 11_403_264, "unit": "B/s", "source": "proc_net_dev"},
            "diskIo": {"devices": ["sda", "sdb"], "readBps": 68_157_440, "writeBps": 31_457_280, "unit": "B/s", "source": "proc_diskstats"},
            "sensors": {"temperatures": [{"id": "soc_thermal", "label": "Cortex-A55 SoC 核心", "celsius": 52.4}, {"id": "board_ntc", "label": "主板供电区 NTC", "celsius": 46.8}], "fans": [{"id": "pwm_fan0", "label": "系统主散热风扇", "rpm": 1480}], "summary": {"maxCelsius": 52.4, "avgCelsius": 49.6, "fanCount": 1}},
            "ups": ups,
        }

    def get_details(self, history_cursor: str | None = None) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        cursor = f"000000000000:{len(self.points)}"
        if history_cursor is None:
            history: dict[str, Any] = {"intervalSec": 60, "maxPoints": 1440, "cursor": cursor, "points": self.points}
        elif history_cursor == cursor:
            history = {"intervalSec": 60, "maxPoints": 1440, "cursor": cursor, "incremental": True, "points": []}
        else:
            history = {"intervalSec": 60, "maxPoints": 1440, "cursor": cursor, "incremental": False, "points": self.points}
        return {
            "ok": True, "sampledAtMs": now_ms, "history": history,
            "drives": {"available": True, "cachedAtMs": now_ms - 18_000, "ttlSec": 300, "standbyProtected": True, "items": [
                {"device": "/dev/sda", "model": "WDC WD40EFZX-68AWUN0", "serial": "WD-WX42D91****", "capacityBytes": 4_000_787_030_016, "rotationRate": 5400, "standby": False, "smartAvailable": True, "smartPassed": True, "temperatureCelsius": 37.0, "powerOnHours": 6420, "reallocatedSectors": 0, "pendingSectors": 0, "offlineUncorrectable": 0, "crcErrors": 0},
                {"device": "/dev/sdb", "model": "ST4000VN006-3CW104", "serial": "ZW618K****", "capacityBytes": 4_000_787_030_016, "rotationRate": 5400, "standby": True, "smartAvailable": False, "smartPassed": None, "temperatureCelsius": None, "powerOnHours": None, "reallocatedSectors": None, "pendingSectors": None, "offlineUncorrectable": None, "crcErrors": None},
            ]},
            "docker": {"available": True, "serviceActive": True, "version": "26.1.4", "cachedAtMs": now_ms - 3_000, "statsTtlSec": 10, "counts": {"total": 2, "running": 1, "exited": 1, "other": 0}, "containers": [
                {"id": "8f21c0ffee01", "name": "miot_central", "image": "registry.mi.com/nas/miot-central:2.4.1", "state": "running", "status": "Up 4 days", "ports": "host-net", "system": True, "stats": {"cpuPercent": "1.8%", "memoryUsage": "92.0MiB / 3.73GiB", "memoryPercent": "2.4%", "networkIo": "128MB / 64MB", "blockIo": "14MB / 3MB", "pids": "24"}},
                {"id": "7c11dead0034", "name": "qbittorrent-nox", "image": "linuxserver/qbittorrent:4.6.5", "state": "exited", "status": "Exited (0) 5h ago", "ports": "", "system": False, "stats": None},
            ]},
        }

class WalkthroughDownloadDriver:
    def __init__(self) -> None:
        self._seq, self._by_gid = 0, {}
        self.downloaded_bytes = 420_000_000

    def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
        self._seq += 1; gid = f"walk-gid-{self._seq}"; self._by_gid[gid] = (host_save_dir, task_name, uri); return gid

    def apply_action(self, _g: str, _a: str) -> None: return None
    def apply_speed_limits(self, _d: int, _u: int) -> None: return None

    def query_task_completion(self, gid: str) -> dict[str, Any]:
        d, name, uri = self._by_gid[gid]
        if "missing-check" in uri:
            return {"status": "missingfiles", "downloadedBytes": 128_000_000, "totalBytes": 512_000_000, "downloadSpeed": 0, "uploadSpeed": 0, "engineCompleted": False, "files": [{"path": str(d / name), "size": 128_000_000}]}
        return {"status": "downloading", "downloadedBytes": self.downloaded_bytes, "totalBytes": 1_280_000_000, "downloadSpeed": 28_500_000, "uploadSpeed": 1_800_000, "engineCompleted": False, "files": [{"path": str(d / name), "size": self.downloaded_bytes}]}


class WalkthroughCloudGateway:
    def __init__(self, provider_id: str) -> None:
        self.provider_id, self.next_poll_result, self._seq = provider_id, {"status": "pending"}, 0

    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, Any]:
        if not app_id or "invalid" in app_id:
            raise CloudProviderError("invalid_app_id", "此 App ID 不可用")
        self._seq += 1
        qr = f"https://qrcode.115.com/scan/{app_id}-{self._seq}" if provider_id == "115sync" else f"https://openapi.alipan.com/qr/{app_id}-{self._seq}"
        return {"qrCodeToken": f"{provider_id}-walk-tok-{self._seq}", "qrUrl": qr, "expiresInSec": 300}

    def poll_device_auth(self, *_a: Any) -> dict[str, Any]: return dict(self.next_poll_result)
    def probe_account_health(self, *_a: Any) -> dict[str, Any]: return {"ok": True}


class AppGatewayHandler(BaseHTTPRequestHandler):
    def log_message(self, *_a: Any) -> None: return

    def _proxy(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        norm = re.sub(r"^/[A-Za-z]:(?=/plugin/)", "", parsed.path)
        q = f"?{parsed.query}" if parsed.query else ""
        names = "|".join(re.escape(k) for k in self.server.plugin_ports)  # type: ignore[attr-defined]
        m_app = re.fullmatch(rf"(/plugin/(?:u?10001)/(?:pluginhub/apps/({names})|({names})))(/.*)?", norm)
        m_hub = re.fullmatch(r"(/plugin/(?:u?10001)/pluginhub)(/.*)?", norm)
        if m_app:
            pub, pid, sub, port, bk = m_app.group(1), m_app.group(2) or m_app.group(3), m_app.group(4) or "/", self.server.plugin_ports[m_app.group(2) or m_app.group(3)], f"/plugin/u10001/{m_app.group(2) or m_app.group(3)}"  # type: ignore[attr-defined]
        elif m_hub:
            pub, sub, port, bk = m_hub.group(1), m_hub.group(2) or "/", self.server.hub_port, "/plugin/u10001/pluginhub"  # type: ignore[attr-defined]
            hook = self.server.hub_chunk_hook  # type: ignore[attr-defined]
            if hook is not None and "/assets/chunks/" in sub:
                override_status = hook(sub)
                if override_status is not None:
                    self.send_response(override_status)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "9")
                    self.end_headers()
                    self.wfile.write(b"Not found")
                    return
        else:
            self.send_response(404); self.end_headers(); self.wfile.write(b"Not found"); return
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        fwd = {"Host": self.headers.get("Host", "127.0.0.1"), "X-Xiaomi-Proxy-Token": self.server.proxy_token, "X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=u10001"}  # type: ignore[attr-defined]
        for h in ("Cookie", "Content-Type", "Accept", "Range", "X-CSRF-Token", "X-Hub-Session", "X-DeviceManager-Session", "X-Dockerctl-Session", "X-Pcbackup-Session", "X-Webdav-Session", "X-Qbittorrent-Session", "X-Motrix-Session", "X-115sync-Session", "X-Aliyundrivesync-Session", "X-Nvr-Session", "Origin", "Sec-Fetch-Site"):
            if self.headers.get(h):
                fwd[h] = self.headers[h]
        req_path = bk + sub + q
        if m_app and pid == "nvr":
            fwd["X-Xiaomi-Nvr-Entry"] = "market"
            fwd["X-Xiaomi-Nvr-Prefix"] = pub
            if sub.startswith("/media/"):
                req_path = pub + sub + q
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            conn.request(self.command, req_path, body, fwd)
            resp = conn.getresponse(); rbody = resp.read()
            if (resp.getheader("Content-Type") or "").lower().startswith("text/html"):
                rbody = rbody.replace(b"__COMMUNITY_BASE_PATH__", pub.encode("utf-8")).replace(b"__PLUGIN_MARKET_PATH__", b"/plugin/10001/pluginhub/")
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                kl = k.lower()
                if kl in ("content-length", "transfer-encoding", "server", "date"): continue
                if kl == "set-cookie":
                    v = re.sub(r";\s*(?:Secure|SameSite=None|Partitioned)\b", "", v.replace(f"Path={bk}/", f"Path={pub}/"), flags=re.IGNORECASE)
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(rbody))); self.end_headers(); self.wfile.write(rbody)
        finally:
            conn.close()

    def do_HEAD(self) -> None: self._proxy()
    def do_GET(self) -> None: self._proxy()
    def do_POST(self) -> None: self._proxy()


class AppGatewayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, hub_port: int, plugin_ports: dict[str, int], proxy_token: str) -> None:
        self.hub_port, self.plugin_ports, self.proxy_token = hub_port, dict(plugin_ports), proxy_token
        self.hub_chunk_hook: Callable[[str], int | None] | None = None
        super().__init__(("127.0.0.1", 0), AppGatewayHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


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


def _seed_nvr_playback_fixture(nvr_engine: ManagedNvrEngine, library: Path) -> None:
    """Seed one camera, one indexed recording, and a running engine stub so playback date rail renders."""
    cam_id = "cam-smoke"
    stream_ref = "stream-smoke"
    cam_dir = library / cam_id
    cam_dir.mkdir(parents=True, exist_ok=True)
    rec_file = cam_dir / "sample.mp4"
    rec_file.write_bytes(b"\x00" * 64)
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    start_dt = now_utc - timedelta(hours=1)
    end_dt = now_utc - timedelta(minutes=30)
    with nvr_engine.lock:
        nvr_engine.secrets.setdefault("streams", {})[stream_ref] = {
            "main": {"url": "rtsp://127.0.0.1:554/main", "username": "", "password": ""},
            "sub": {"url": "rtsp://127.0.0.1:554/sub", "username": "", "password": ""},
        }
        nvr_engine.config["cameras"][cam_id] = {
            "id": cam_id,
            "name": "玄关门口",
            "enabled": True,
            "recordingEnabled": True,
            "audioEnabled": True,
            "streamRef": stream_ref,
            "probed": None,
            "recordingMode": "continuous",
            "motionSensitivity": "medium",
            "recordingRules": [],
        }
        nvr_engine._storage_cache = None
        nvr_engine._live_cache = None
        db_path = nvr_engine.database_path
    with sqlite3.connect(db_path) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS recordings("
            "id TEXT PRIMARY KEY,camera_id TEXT,file_path TEXT,format TEXT,"
            "started_at TEXT,ended_at TEXT,duration REAL,file_size INTEGER)"
        )
        db.execute(
            "INSERT OR REPLACE INTO recordings(id,camera_id,file_path,format,started_at,ended_at,duration,file_size)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (
                "rec-smoke-1",
                cam_id,
                str(rec_file),
                "h264",
                start_dt.strftime("%Y-%m-%d %H:%M:%S"),
                end_dt.strftime("%Y-%m-%d %H:%M:%S"),
                1800.0,
                rec_file.stat().st_size,
            ),
        )
        db.commit()
    nvr_engine.process = types.SimpleNamespace(
        pid=os.getpid(),
        poll=lambda: None,
        terminate=lambda: None,
        wait=lambda timeout=None: 0,
        kill=lambda: None,
    )
    nvr_engine.started = time.monotonic()
    nvr_engine._alive = lambda: True  # type: ignore[method-assign]
    nvr_engine._live_summary = lambda _pid: ({cam_id: {"online": True, "recording": True}}, True)  # type: ignore[method-assign]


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


def verify_lazy_modal_resilience(
    cdp: CDPClient,
    gw_srv: AppGatewayServer,
    gw_p: int,
    nav: Callable[[str, str], None],
    wait_u: Callable[[str, float], bool],
    press: Callable[[str, int], None],
    esc: Callable[[], None],
) -> tuple[bool, bool]:
    """Verify delayed-chunk Escape cancellation/Tab trap and 404 chunk recovery at 390px."""
    cdp.call("Network.enable")
    cdp.call("Network.setCacheDisabled", {"cacheDisabled": True})
    try:
        return _verify_lazy_modal_resilience_inner(cdp, gw_srv, gw_p, nav, wait_u, press, esc)
    finally:
        cdp.call("Network.setCacheDisabled", {"cacheDisabled": False})


def _verify_lazy_modal_resilience_inner(
    cdp: CDPClient,
    gw_srv: AppGatewayServer,
    gw_p: int,
    nav: Callable[[str, str], None],
    wait_u: Callable[[str, float], bool],
    press: Callable[[str, int], None],
    esc: Callable[[], None],
) -> tuple[bool, bool]:
    # 1. Delayed UpdateCenterDialog chunk: Tab stays trapped, Esc cancels, late arrival never pops up.
    chunk_requested = threading.Event()
    release_chunk = threading.Event()

    def delay_hook(sub: str) -> int | None:
        if "UpdateCenterDialog-" in sub:
            chunk_requested.set()
            release_chunk.wait(timeout=10.0)
        return None

    delayed_cancel_ok = False
    gw_srv.hub_chunk_hook = delay_hook
    try:
        nav(f"http://127.0.0.1:{gw_p}/plugin/10001/pluginhub/index.html?smoke=lazy-delay", "#pluginGrid")
        wait_u("document.querySelectorAll('#pluginGrid [data-plugin-id]').length === 9", 10.0)
        cdp.eval_js("document.getElementById('updateCenterBtn')?.click()")
        assert chunk_requested.wait(timeout=5.0), "Expected delayed UpdateCenterDialog chunk request"
        wait_u("Boolean(document.querySelector('[data-testid=\"hg-view-load-pending\"]'))", 5.0)
        tab_trapped = True
        for _ in range(3):
            press("Tab", 9)
            time.sleep(0.05)
            in_modal = bool(cdp.eval_js(
                "Boolean(document.querySelector('[data-testid=\"hg-view-load-pending\"]')?.contains(document.activeElement))"
            ))
            tab_trapped = tab_trapped and in_modal
        esc()
        wait_u(
            "!document.querySelector('[data-testid=\"hg-view-load-pending\"]') && document.activeElement?.id === 'updateCenterBtn'",
            5.0,
        )
        release_chunk.set()
        time.sleep(0.45)
        no_late_popup = bool(cdp.eval_js(
            "!document.querySelector('[role=\"dialog\"]') && document.querySelectorAll('#pluginGrid [data-plugin-id]').length === 9"
        ))
        delayed_cancel_ok = tab_trapped and no_late_popup
    finally:
        release_chunk.set()
        gw_srv.hub_chunk_hook = None

    # 2. 404 UpdateCenterDialog chunk: boundary catches locally, offers Close/Reload, market remains usable.
    chunk_404_hit = threading.Event()

    def not_found_hook(sub: str) -> int | None:
        if "UpdateCenterDialog-" in sub:
            chunk_404_hit.set()
            return 404
        return None

    chunk_404_ok = False
    console_before = len(cdp.console_errors)
    page_before = len(cdp.page_errors)
    gw_srv.hub_chunk_hook = not_found_hook
    try:
        nav(f"http://127.0.0.1:{gw_p}/plugin/10001/pluginhub/index.html?smoke=lazy-404", "#pluginGrid")
        wait_u("document.querySelectorAll('#pluginGrid [data-plugin-id]').length === 9", 10.0)
        cdp.eval_js("document.getElementById('updateCenterBtn')?.click()")
        assert chunk_404_hit.wait(timeout=5.0), "Expected 404 UpdateCenterDialog chunk request"
        wait_u("Boolean(document.querySelector('[data-testid=\"hg-view-load-error\"]'))", 5.0)
        error_ui_ok = bool(cdp.eval_js("""(() => {
            const dlg = document.querySelector('[data-testid="hg-view-load-error"]');
            const dismiss = document.querySelector('[data-testid="hg-view-load-error-dismiss"]');
            const reload = document.querySelector('[data-testid="hg-view-load-error-reload"]');
            const cards = document.querySelectorAll('#pluginGrid [data-plugin-id]').length;
            return Boolean(dlg && dismiss && reload && cards === 9 && location.search === '?smoke=lazy-404');
        })()"""))
        cdp.eval_js("document.querySelector('[data-testid=\"hg-view-load-error-dismiss\"]')?.click()")
        wait_u(
            "!document.querySelector('[data-testid=\"hg-view-load-error\"]') && document.activeElement?.id === 'updateCenterBtn'",
            5.0,
        )
        # Verify the market underneath is still interactive after dismissing the 404 error modal.
        cdp.eval_js("document.querySelector('.hg-search-input')?.focus()")
        cdp.call("Input.insertText", {"text": "Docker"})
        wait_u("document.querySelectorAll('#pluginGrid [data-plugin-id]').length === 1", 5.0)
        cdp.eval_js("document.querySelector('.hg-search-clear')?.click()")
        wait_u("document.querySelectorAll('#pluginGrid [data-plugin-id]').length === 9", 5.0)
        no_page_errors = len(cdp.page_errors) == page_before
        chunk_404_ok = error_ui_ok and no_page_errors
    finally:
        gw_srv.hub_chunk_hook = None
        # Keep any unexpected console errors, trimming only expected intentional 404/boundary logs.
        expected_tokens = ("UpdateCenterDialog-", "Failed to fetch dynamically imported module", "ViewLoadBoundary", "404")
        del_indices = [
            idx for idx in range(console_before, len(cdp.console_errors))
            if any(tok in cdp.console_errors[idx] for tok in expected_tokens)
        ]
        for idx in reversed(del_indices):
            cdp.console_errors.pop(idx)

    return delayed_cancel_ok, chunk_404_ok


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
    "lazyDelayedEscCancelVerified",
    "lazy404MarketUsableVerified",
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


def run_walkthrough(output_dir: Path, capture_screenshots: bool = False) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    dm_mod, chrome_bin = _load_devicemanager_module(), find_chromium_binary()
    with tempfile.TemporaryDirectory(prefix="ui-smoke-") as tmp:
        root = Path(tmp)
        installer = build_walkthrough_fixture(root)
        proxy_tok = "ui-smoke-proxy-secret"
        pool_mount = root / "pool"
        for d in ("Photos", "Photos/2026", "MediaLibrary", "WorkArchive", "Documents"):
            (pool_mount / "u10001" / "data" / d).mkdir(parents=True, exist_ok=True)

        kw_proxy = {"user_id": "u10001", "admin_users": {"u10001", "10001"}, "dev": False, "trusted_proxy": True, "proxy_token": proxy_tok, "require_account_header": True}
        hub_app = HubWebServer(("127.0.0.1", 0), installer=installer, admin_users={"u10001", "10001"}, trusted_proxy=True, proxy_token=proxy_tok, require_account_header=True, state_dir=root / "h_app", internal_notification_socket=("127.0.0.1", 0))
        assert hub_app.internal_notification_server is not None
        notif_addr = hub_app.internal_notification_server.server_address
        assert isinstance(notif_addr, tuple)
        notif_reporters: list[HubNotificationReporter] = []
        hub_lan = HubWebServer(("127.0.0.1", 0), installer=installer, admin_users={"u10001", "10001"}, trusted_proxy=False, shared_security_from=hub_app)
        password = "walkthrough-owner-password"
        hub_lan.lan_auth.reset_password(password)
        dm_b = MockDeviceMonitorBackend(root / "dm_st", dm_mod.UpsMonitorPairing(root / "dm_st"))
        dm_srv = dm_mod.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=dm_b, ui_dir=REPO_ROOT / "adapters" / "devicemanager" / "ui", **kw_proxy)

        finish_pull = threading.Event()
        cache_attached = threading.Event()
        dk_lock = threading.Lock()
        dk_volumes: dict[str, dict[str, Any]] = {
            "miot_data": {"Name": "miot_data", "Driver": "local", "Mountpoint": "/var/lib/docker/volumes/miot_data/_data", "Scope": "local", "CreatedAt": "2026-10-01T08:00:00Z", "Labels": {}},
            "jellyfin_config": {"Name": "jellyfin_config", "Driver": "local", "Mountpoint": "/var/lib/docker/volumes/jellyfin_config/_data", "Scope": "local", "CreatedAt": "2026-10-18T12:30:00Z", "Labels": {}},
            "unused_cache": {"Name": "unused_cache", "Driver": "local", "Mountpoint": "/var/lib/docker/volumes/unused_cache/_data", "Scope": "local", "CreatedAt": "2026-10-22T09:00:00Z", "Labels": {}},
        }
        bridge_nid = "a" * 64
        miot_nid = "b" * 64
        media_nid = "c" * 64
        dk_networks: dict[str, dict[str, Any]] = {
            bridge_nid: {"Id": bridge_nid, "Name": "bridge", "Driver": "bridge", "Scope": "local", "Internal": False, "Ingress": False, "IPAM": {"Config": [{"Subnet": "172.17.0.0/16", "Gateway": "172.17.0.1"}]}, "Containers": {}},
            miot_nid: {"Id": miot_nid, "Name": "miot_internal", "Driver": "bridge", "Scope": "local", "Internal": True, "Ingress": False, "IPAM": {"Config": [{"Subnet": "172.18.0.0/24", "Gateway": "172.18.0.1"}]}, "Containers": {}},
            media_nid: {"Id": media_nid, "Name": "media_net", "Driver": "bridge", "Scope": "local", "Internal": False, "Ingress": False, "IPAM": {"Config": [{"Subnet": "172.28.0.0/16", "Gateway": "172.28.0.1"}]}, "Containers": {}},
        }
        dk_net_seq = [3]

        def fake_dk(argv: list[str], _t: float) -> tuple[int, str, str]:
            v = argv[1] if len(argv) > 1 else ""
            sub = argv[2] if len(argv) > 2 else ""
            if v == "ps":
                return 0, json.dumps({"ID": "99aa", "Names": "miot_central", "Image": "mi:2.4", "State": "running", "Status": "Up", "Ports": "host"}) + "\n" + json.dumps({"ID": "1122", "Names": "jellyfin-hw", "Image": "jellyfin:10", "State": "running", "Status": "Up", "Ports": "8096"}) + "\n", ""
            if v == "stats":
                return 0, json.dumps({"Name": "miot_central", "CPUPerc": "0.8%", "MemUsage": "84MiB / 3.7GiB"}) + "\n", ""
            if v == "container" and sub == "inspect":
                mounts = [{"Type": "volume", "Name": "jellyfin_config"}]
                if cache_attached.is_set():
                    mounts.append({"Type": "volume", "Name": "unused_cache"})
                return 0, "\n".join([
                    json.dumps({"id": "99aa", "restartPolicy": "always", "mounts": [{"Type": "volume", "Name": "miot_data"}], "networks": {"miot_internal": {"NetworkID": miot_nid}}}),
                    json.dumps({"id": "1122", "restartPolicy": "unless-stopped", "mounts": mounts, "networks": {"bridge": {"NetworkID": bridge_nid}}}),
                ]) + "\n", ""
            if v == "volume":
                with dk_lock:
                    if sub == "ls":
                        return 0, ("\n".join(dk_volumes) + "\n") if dk_volumes else "", ""
                    if sub == "inspect":
                        refs = argv[argv.index("--") + 1:] if "--" in argv else []
                        return 0, json.dumps([dk_volumes[r] for r in refs if r in dk_volumes]), ""
                    if sub == "create":
                        name = argv[-1]
                        dk_volumes.setdefault(name, {"Name": name, "Driver": "local", "Mountpoint": f"/var/lib/docker/volumes/{name}/_data", "Scope": "local", "CreatedAt": "2026-11-28T09:00:00Z", "Labels": {}})
                        return 0, name + "\n", ""
                    if sub == "rm":
                        target = argv[-1]
                        dk_volumes.pop(target, None)
                        return 0, target + "\n", ""
            if v == "network":
                with dk_lock:
                    if sub == "ls":
                        if "--no-trunc" in argv:
                            return 0, ("\n".join(dk_networks) + "\n") if dk_networks else "", ""
                        return 0, ("\n".join(n["Name"] for n in dk_networks.values()) + "\n") if dk_networks else "", ""
                    if sub == "inspect":
                        refs = argv[argv.index("--") + 1:] if "--" in argv else []
                        return 0, json.dumps([dk_networks[r] for r in refs if r in dk_networks]), ""
                    if sub == "create":
                        name = argv[-1]
                        dk_net_seq[0] += 1
                        nid = f"{dk_net_seq[0]:064x}"
                        subnet = argv[argv.index("--subnet") + 1] if "--subnet" in argv else "172.29.0.0/16"
                        gateway = argv[argv.index("--gateway") + 1] if "--gateway" in argv else ""
                        dk_networks[nid] = {"Id": nid, "Name": name, "Driver": "bridge", "Scope": "local", "Internal": "--internal" in argv, "Ingress": False, "IPAM": {"Config": [{"Subnet": subnet, "Gateway": gateway}]}, "Containers": {}}
                        return 0, nid + "\n", ""
                    if sub == "rm":
                        target = argv[-1]
                        rm_id = next((k for k, n in dk_networks.items() if k == target or n["Name"] == target), None)
                        if rm_id:
                            dk_networks.pop(rm_id, None)
                        return 0, target + "\n", ""
            if v == "images":
                images = [
                    {"ID": "sha256:aa", "Repository": "jellyfin/jellyfin", "Tag": "10", "Size": "1GB", "CreatedAt": "2026-11-05 10:00:00 +0000 UTC"},
                    {"ID": "sha256:cc", "Repository": "registry.cn-hangzhou.aliyuncs.com/example_namespace/very_long_service_image_name_for_mobile", "Tag": "2026.12.08-arm64-release", "Size": "256MB", "CreatedAt": "2026-11-04 09:00:00 +0000 UTC"},
                ]
                if finish_pull.is_set():
                    images.append({"ID": "sha256:bb", "Repository": "alpine", "Tag": "latest", "Size": "8MB"})
                return 0, "\n".join(map(json.dumps, images)), ""
            if v == "pull":
                if not finish_pull.wait(timeout=15):
                    return 1, "", "Timed out waiting for the background operation card"
                return 0, "aaa111: Pull complete\n", ""
            return 0, "", ""

        dk_notifier = HubNotificationReporter("dockerctl", "Docker 控制台", tcp_address=notif_addr)
        notif_reporters.append(dk_notifier)
        dk_srv = DockerCtlHTTPServer(("127.0.0.1", 0), backend=DockerCtlBackend(state_dir=root / "dk_s", compose_dir=root / "dk_c", pool_mount=pool_mount, owner_id="u10001", cmd_runner=fake_dk, http_long_op_wait_sec=0, notification_reporter=dk_notifier), ui_dir=REPO_ROOT / "adapters" / "dockerctl" / "ui", **kw_proxy)
        pcb_b = PcBackupBackend(state_dir=root / "pcb_s", pool_mount=pool_mount, owner_id="u10001")
        pairing_doc = pcb_b.create_pairing(nas_url="https://127.0.0.1:18443", cert_sha256="b" * 64, label="Smoke")
        import base64 as _b64
        pair_code = json.loads(_b64.urlsafe_b64decode(pairing_doc["pairingBundle"].split(":", 1)[1] + "===").decode())["pairCode"]
        exch_doc = pcb_b.exchange_pairing(
            pair_code=pair_code,
            device_name="Studio-PC",
            authorized_sources=[{"sourceId": "src-studio", "displayName": "Workspace", "displayPath": r"D:\Workspace", "available": True, "revoked": False}],
        )
        pcb_b.create_job(device_id=exch_doc["deviceId"], source_id="src-studio", nas_target_path="/nas/pool0/u10001/data/WorkArchive", schedule="6h")
        pcb_srv = PcBackupHTTPServer(("127.0.0.1", 0), backend=pcb_b, ui_dir=REPO_ROOT / "adapters" / "pcbackup" / "ui", lan_tls_cert_sha256="b" * 64, **kw_proxy)
        finish_webdav_copy = threading.Event()

        def walkthrough_rclone(_binary, args, **_kwargs):
            if args[0] == "copy":
                return (0 if finish_webdav_copy.wait(timeout=15) else 1), "", ""
            return 0, json.dumps([{"Name": "Backup", "IsDir": True}]), ""

        wd_b = WebdavBackend(state_dir=root / "wd_s", pool_mount=pool_mount, owner_id="u10001", rclone_runner=walkthrough_rclone)
        wd_c = wd_b.upsert_connection(name="家庭备份盘", url="http://192.168.31.200:5005/dav", username="admin", password="pw")
        wd_b.create_task(name="相册同步", direction="upload", connection_id=wd_c["id"], nas_path="/nas/pool0/u10001/data/Photos", remote_path="/Backup", schedule="6h")
        wd_srv = WebdavHTTPServer(("127.0.0.1", 0), backend=wd_b, ui_dir=REPO_ROOT / "adapters" / "webdav" / "ui", **kw_proxy)
        qb_driver = WalkthroughDownloadDriver()
        qb_notifier = HubNotificationReporter("qbittorrent", "qBittorrent", tcp_address=notif_addr)
        notif_reporters.append(qb_notifier)
        qb_b = DownloadBackend(provider_id="qbittorrent", state_dir=root / "qb_s", pool_mount=pool_mount, owner_id="u10001", driver=qb_driver, notification_reporter=qb_notifier)
        active_task = qb_b.create_task(source_uri="magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Ubuntu-24.04.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
        qb_b.create_task(source_uri="https://mirrors.example.org/missing-check/ArchLinux-2026.torrent", save_path="/nas/pool0/u10001/data/Documents")
        qb_srv = DownloadHTTPServer(("127.0.0.1", 0), backend=qb_b, ui_dir=REPO_ROOT / "adapters" / "qbittorrent" / "ui", **kw_proxy)
        mx_notifier = HubNotificationReporter("motrix", "Motrix", tcp_address=notif_addr)
        notif_reporters.append(mx_notifier)
        mx_b = DownloadBackend(provider_id="motrix", state_dir=root / "mx_s", pool_mount=pool_mount, owner_id="u10001", driver=WalkthroughDownloadDriver(), notification_reporter=mx_notifier)
        mx_srv = DownloadHTTPServer(("127.0.0.1", 0), backend=mx_b, ui_dir=REPO_ROOT / "adapters" / "motrix" / "ui", **kw_proxy)
        gw_115 = WalkthroughCloudGateway("115sync")
        c115_srv = CloudSyncHTTPServer(("127.0.0.1", 0), backend=CloudSyncBackend(provider_id="115sync", state_dir=root / "115_s", pool_mount=pool_mount, owner_id="u10001", gateway=gw_115), ui_dir=REPO_ROOT / "adapters" / "115sync" / "ui", **kw_proxy)
        ali_srv = CloudSyncHTTPServer(("127.0.0.1", 0), backend=CloudSyncBackend(provider_id="aliyundrivesync", state_dir=root / "ali_s", pool_mount=pool_mount, owner_id="u10001", gateway=WalkthroughCloudGateway("aliyundrivesync")), ui_dir=REPO_ROOT / "adapters" / "aliyundrivesync" / "ui", **kw_proxy)
        nvr_sandbox = DataPoolSandbox(pool_mount, "u10001", require_ready=True)
        nvr_engine = ManagedNvrEngine(root / "nvr_s", nvr_sandbox, root / "unused-nvr-bin")
        nvr_notifier = HubNotificationReporter("nvr", "摄像头录像", tcp_address=notif_addr)
        notif_reporters.append(nvr_notifier)
        nvr_media = NvrMedia(nvr_engine, nvr_sandbox, notification_reporter=nvr_notifier)
        nvr_srv = NvrHTTPServer(("127.0.0.1", 0), engine=nvr_engine, media=nvr_media, install_state=installer.state_dir / "nvr.json", ui_dir=REPO_ROOT / "adapters" / "nvr" / "ui", **kw_proxy)
        gw_srv = AppGatewayServer(hub_port=hub_app.server_port, plugin_ports={"devicemanager": dm_srv.server_port, "dockerctl": dk_srv.server_port, "pcbackup": pcb_srv.server_port, "webdav": wd_srv.server_port, "qbittorrent": qb_srv.server_port, "motrix": mx_srv.server_port, "115sync": c115_srv.server_port, "aliyundrivesync": ali_srv.server_port, "nvr": nvr_srv.server_port}, proxy_token=proxy_tok)

        # Give synthetic pages a real, isolated storage origin. Only serve the fixture files.
        fixtures = root / "ui-fixtures"
        for name in ("tests/webapp_shell_copy.html", "hub/web/styles.css", "hub/web/webapp-shell.css", "hub/web/webapp-shell.js"):
            (fixtures / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / name, fixtures / name)
        fixture_srv = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(fixtures)))
        fixture_origin = f"http://127.0.0.1:{fixture_srv.server_port}"
        servers = [hub_app, hub_lan, dm_srv, dk_srv, pcb_srv, wd_srv, qb_srv, mx_srv, c115_srv, ali_srv, nvr_srv, gw_srv, fixture_srv]
        for s in servers:
            threading.Thread(target=s.serve_forever, daemon=True).start()

        proc: subprocess.Popen[bytes] | None = None
        ws_url = ""
        for idx in range(2):
            prof = root / f"chrome-prof-{idx}"; prof.mkdir(parents=True, exist_ok=True)
            proc = subprocess.Popen([chrome_bin, "--headless=new", "--remote-debugging-port=0", "--remote-allow-origins=*", f"--user-data-dir={prof}", "--no-first-run", "--no-default-browser-check", "--disable-background-networking", "--disable-dev-shm-usage", "--password-store=basic", "--use-mock-keychain", "--disable-sync", "--disable-extensions", "--disable-gpu", "--no-sandbox", "--hide-scrollbars", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            port_f, dl, cdp_p = prof / "DevToolsActivePort", time.time() + 45.0, None
            while time.time() < dl and proc.poll() is None:
                if cdp_p is None and port_f.is_file():
                    lines = port_f.read_text(encoding="utf-8").splitlines()
                    cdp_p = int(lines[0].strip()) if lines and lines[0].strip().isdigit() else None
                if cdp_p is not None:
                    try:
                        with _NO_PROXY_OPEN(f"http://127.0.0.1:{cdp_p}/json/list", timeout=2.0) as r:
                            pts = [t for t in json.loads(r.read().decode("utf-8")) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                            if pts:
                                ws_url = str(pts[0]["webSocketDebuggerUrl"]); break
                    except Exception:
                        pass
                time.sleep(0.05)
            if ws_url:
                break
            proc.terminate(); proc.wait(timeout=5)
        if not ws_url or proc is None:
            for s in servers: s.shutdown(); s.server_close()
            raise RuntimeError("Timed out waiting for headless Chromium CDP target")

        captures: list[dict[str, Any]] = []
        cdp: CDPClient | None = None
        try:
            cdp = CDPClient(ws_url)
            cdp.call("Page.enable"); cdp.call("Runtime.enable"); cdp.call("DOM.enable")
            gw_p, lan_p, cur_w = gw_srv.server_port, hub_lan.server_port, 1280

            def set_env(w: int, h: int, dpr: float, mob: bool, theme: str) -> None:
                nonlocal cur_w; cur_w = w
                cdp.call("Emulation.setDeviceMetricsOverride", {"width": w, "height": h, "deviceScaleFactor": dpr, "mobile": mob, "screenWidth": w, "screenHeight": h})
                cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5} if mob else {"enabled": False})
                cdp.call("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": theme}]})

            def wait_u(pred: str, sec: float = 12.0) -> bool:
                dl = time.monotonic() + sec
                while time.monotonic() < dl:
                    if cdp.eval_js(pred): return True
                    time.sleep(0.02)
                raise TimeoutError(f"Walkthrough timed out waiting for: {pred}")

            def wait_animations(selector: str | None = None, *, in_shadow: bool = False, timeout: float = 1.0) -> None:
                cdp.eval_js("new Promise(resolve => requestAnimationFrame(() => resolve(true)))")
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
                    if cdp.eval_js(pred):
                        return
                    time.sleep(0.02)

            def set_theme(t: str) -> None:
                changed = cdp.eval_js(f"""(() => {{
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
                    wait_animations(timeout=1.0)

            def nav(url: str, sel: str = ".hg-topbar") -> None:
                cdp.call("Page.navigate", {"url": url})
                wait_u(f"location.href === {json.dumps(url)} && document.readyState === 'complete' && Boolean(document.querySelector({json.dumps(sel)}))")

            checked_menu_keys: set[str] = set()

            def press(key: str, virtual: int) -> None:
                for event_type in ("keyDown", "keyUp"):
                    event: dict[str, Any] = {"type": event_type, "key": key, "code": key, "windowsVirtualKeyCode": virtual}
                    # With no text, CDP keyDown does not synthesize Enter's
                    # native button activation (Chromium's keypress event).
                    if key == "Enter" and event_type == "keyDown":
                        event.update(text="\r", unmodifiedText="\r")
                    cdp.call("Input.dispatchKeyEvent", event)

            def check_menu_keys(trigger_id: str, change_view: Callable[[], None] | None = None) -> None:
                if trigger_id in checked_menu_keys:
                    return
                trigger = f"document.getElementById({json.dumps(trigger_id)})"
                cdp.eval_js(f"{trigger}.focus()")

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

                press("Enter", 13)
                wait_u(focused_edge("0"), 4.0)
                press("End", 35)
                wait_u(focused_edge("items.length - 1"), 4.0)
                if change_view:
                    change_view()  # keep the open menu and its focused item
                    wait_u(focused_edge("items.length - 1"), 4.0)
                press("ArrowDown", 40)
                wait_u(focused_edge("0"), 4.0)
                press("ArrowUp", 38)
                wait_u(focused_edge("items.length - 1"), 4.0)
                press("Escape", 27)
                wait_u(f"{trigger}.getAttribute('aria-expanded') === 'false' && document.activeElement === {trigger}", 4.0)
                checked_menu_keys.add(trigger_id)

            def choose_menu_item(trigger_id: str, item_id: str) -> None:
                check_menu_keys(trigger_id)
                cdp.eval_js(f"document.getElementById({json.dumps(trigger_id)}).click()")
                item = f"document.getElementById({json.dumps(item_id)})"
                wait_u(f"Boolean({item}?.getClientRects().length)")
                cdp.eval_js(f"{item}.click()")

            def picker_fills_viewport(test_id: str) -> bool:
                backdrop_sel = json.dumps(f'[data-testid="{test_id}-sheet-backdrop"]')
                sheet_sel = json.dumps(f'[data-testid="{test_id}-sheet"]')
                wait_u(f"""(() => {{
                    const backdrop = document.querySelector({backdrop_sel});
                    const sheet = document.querySelector({sheet_sel});
                    if (!backdrop || !sheet) return false;
                    const settled = (el) => typeof el.getAnimations !== 'function' || el.getAnimations().every((a) => a.playState !== 'running');
                    const br = backdrop.getBoundingClientRect(), sr = sheet.getBoundingClientRect();
                    return settled(backdrop) && settled(sheet) && Math.abs(sr.bottom - br.bottom) <= 1;
                }})()""", 5.0)
                return bool(cdp.eval_js(f"""(() => {{
                    const el = document.querySelector({backdrop_sel});
                    if (!el || el.closest('.hg-dm-panel')) return false;
                    const r = el.getBoundingClientRect();
                    return Math.abs(r.left) <= 1 && Math.abs(r.top) <= 1
                        && Math.abs(r.width - innerWidth) <= 1 && Math.abs(r.height - innerHeight) <= 1;
                }})()"""))

            def wait_for_market_icons() -> None:
                wait_u("""(() => {
                    const hubIcon = document.querySelector('img.hg-brand-logo');
                    const cards = [...document.querySelectorAll('#pluginGrid [data-plugin-id]')];
                    return hubIcon?.complete && hubIcon.naturalWidth === 256 && hubIcon.naturalHeight === 256
                        && cards.length === 9 && cards.every(card => {
                        const img = card.querySelector('.hg-plugin-icon-img');
                        return img?.complete && img.naturalWidth > 0 && img.naturalWidth === img.naturalHeight
                            && new URL(img.src).pathname.endsWith('/icons/' + card.dataset.pluginId + '.png');
                    });
                })()""")

            def wait_for_brand_logo(in_shadow: bool = False, expected_suffix: str = "/icon.svg") -> None:
                root_expr = "document.getElementById('managedPluginView')?.shadowRoot" if in_shadow else "document"
                wait_u(f"""(() => {{
                    const r = {root_expr};
                    const img = r?.querySelector('img.hg-brand-logo');
                    if (!img || !img.complete || img.naturalWidth <= 0 || img.naturalHeight <= 0) return false;
                    return new URL(img.src, window.location.href).pathname.endsWith({json.dumps(expected_suffix)});
                }})()""")

            def _probe_has_violation(entry: dict[str, Any]) -> bool:
                audit = entry["audit"]
                if (
                    int(audit.get("horizontalOverflowPx", 0)) > 0
                    or audit.get("unlabeledControls")
                    or audit.get("clippedButtons")
                    or audit.get("contrastWarnings")
                ):
                    return True
                screen_prefix = f"{entry['name']}:"
                return any(err.startswith(screen_prefix) for err in validate_expected_inner_checks([entry]))

            def snap(name: str, env_id: str, full: bool = False) -> None:
                pr = cdp.eval_js(AUDIT_PROBE_JS)
                pr["requestedWidth"] = cur_w
                pr["horizontalOverflowPx"] = max(int(pr["horizontalOverflowPx"]), max(0, int(pr["innerWidth"]) - cur_w))
                entry: dict[str, Any] = {"name": name, "environment": env_id, "screenshot": None, "audit": pr}
                if capture_screenshots or _probe_has_violation(entry):
                    p = output_dir / f"{name}.png"
                    cdp.screenshot(p, full_page=full)
                    entry["screenshot"] = str(p)
                captures.append(entry)

            def esc() -> None:
                for t in ("keyDown", "keyUp"):
                    cdp.call("Input.dispatchKeyEvent", {"type": t, "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
                cdp.eval_js("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))")

            app_url = lambda pid: f"http://127.0.0.1:{gw_p}/plugin/10001/pluginhub/apps/{pid}/index.html"

            nav(f"{fixture_origin}/tests/webapp_shell_copy.html", "[data-copy-result]")
            copy_result = cdp.eval_js("document.documentElement.dataset.copyResult")
            if copy_result != "passed":
                raise AssertionError(f"Web app desktop copy fallback: {copy_result}")

            # ENV 1: PC Xiaomi App (/C:/plugin/... + 20px host font + Shadow DOM)
            set_env(1280, 800, 1.25, False, "light")
            nav(f"http://127.0.0.1:{gw_p}/C:/plugin/10001/pluginhub/index.html", "#pluginGrid")
            wait_for_market_icons()
            cdp.eval_js("document.documentElement.style.fontSize = '20px';"); set_theme("light")
            desktop_micro_app_scroll_ok = bool(cdp.eval_js("(()=>{const sh=document.querySelector('.hg-app-shell[data-host-channel=\"desktop_micro_app\"]');const sc=sh?.querySelector(':scope > .hg-desktop-scrollport[data-hg-scroll-container=\"true\"]');if(!sh||!sc)return false;const scs=getComputedStyle(sh);const ov=getComputedStyle(sc).overflowY;return scs.contain.includes('layout') && scs.contain.includes('paint') && scs.overflowY==='hidden' && (ov==='auto'||ov==='scroll') && sc.clientHeight <= window.innerHeight + 2;})()"))

            # Verify official app monitor normal state (+2 flat pill, alert non-gradient uniform fill, and 3-bar 36x36 Hub menu icon)
            official_normal_ok = bool(cdp.eval_js("(()=>{const btn=document.querySelector('[data-testid=\"official-apps-normal-trigger\"]');const cnt=btn?.querySelector('[data-testid=\"official-apps-normal-count\"]');if(!btn||(cnt?.textContent||'').trim()!=='+2')return false;const s=getComputedStyle(btn);if(s.backgroundImage!=='none'||s.boxShadow!=='none'||s.borderTopWidth!=='0px')return false;if((document.body.innerText||'').includes('未装官方插件'))return false;btn.click();return true;})()"))
            wait_u("Boolean(document.querySelector('[data-testid=\"official-apps-normal-popover\"]'))", 5.0)
            official_popover_ok = bool(official_normal_ok and cdp.eval_js("(()=>{const pop=document.querySelector('[data-testid=\"official-apps-normal-popover\"]');if(!pop)return false;const txt=pop.textContent||'';return txt.includes('正常运行中的官方应用（1）') && txt.includes('正常运行中的其他应用（1）') && txt.includes('迅雷下载') && txt.includes('百度网盘');})()"))
            esc()
            official_popover_closed = bool(official_popover_ok and wait_u("Boolean(!document.querySelector('[data-testid=\"official-apps-normal-popover\"]'))", 5.0))
            hub_menu_btn_geometry_ok = bool(cdp.eval_js("(()=>{const btn=document.getElementById('hubMoreMenuBtn');const svg=btn?.querySelector('svg');if(!btn||!svg)return false;const br=btn.getBoundingClientRect(),sr=svg.getBoundingClientRect();return br.width>=34 && br.height>=34 && sr.width>=16 && sr.height>=16 && svg.querySelectorAll('line').length===3;})()"))

            # Verify Hub category segmented sliding thumb moves across full range without overflow, then restore 'all'
            hub_slider_before = cdp.eval_js("(()=>{const seg=document.querySelector('.hg-toolbar-row .hg-segmented');const th=seg?.querySelector('.hg-sliding-thumb');const radios=[...(seg?.querySelectorAll('[role=\"radio\"]')||[])];if(!seg||seg.getAttribute('role')!=='radiogroup'||!th||radios.length<2)return null;const t0=th.getBoundingClientRect().left;window.__hgSliderMaxOverflow=0;window.__hgSliderTracking=true;const probe=()=>{if(!window.__hgSliderTracking)return;window.__hgSliderMaxOverflow=Math.max(window.__hgSliderMaxOverflow,seg.scrollWidth-seg.clientWidth);requestAnimationFrame(probe);};requestAnimationFrame(probe);radios[radios.length-1].click();return {w:th.getBoundingClientRect().width,t0};})()")
            if isinstance(hub_slider_before, dict):
                t0_val = float(hub_slider_before.get("t0", 0))
                wait_u(f"Boolean((() => {{ const th = document.querySelector('.hg-toolbar-row .hg-segmented .hg-sliding-thumb'); return th && th.getBoundingClientRect().left > {t0_val!r} + 20; }})())", 5.0)
                wait_animations(".hg-toolbar-row .hg-segmented .hg-sliding-thumb", timeout=1.0)
            hub_slider_moved = cdp.eval_js("(()=>{const seg=document.querySelector('.hg-toolbar-row .hg-segmented');const th=seg?.querySelector('.hg-sliding-thumb');const radios=[...(seg?.querySelectorAll('[role=\"radio\"]')||[])];if(!seg||!th||!radios.length)return null;const t1=th.getBoundingClientRect().left;radios[0].click();return t1;})()")
            if isinstance(hub_slider_before, dict):
                t0_val = float(hub_slider_before.get("t0", 0))
                wait_u(f"Boolean((() => {{ const th = document.querySelector('.hg-toolbar-row .hg-segmented .hg-sliding-thumb'); return th && Math.abs(th.getBoundingClientRect().left - {t0_val!r}) <= 2; }})())", 5.0)
                wait_animations(".hg-toolbar-row .hg-segmented .hg-sliding-thumb", timeout=1.0)
            hub_slider_max_overflow = cdp.eval_js("(()=>{window.__hgSliderTracking=false;return Number(window.__hgSliderMaxOverflow ?? 999);})()")
            hub_slider_ok = bool(isinstance(hub_slider_before, dict) and float(hub_slider_before.get("w", 0)) > 20 and isinstance(hub_slider_moved, (int, float)) and float(hub_slider_moved) > float(hub_slider_before.get("t0", 0)) + 20)
            slider_no_overflow_ok = bool(hub_slider_ok and isinstance(hub_slider_max_overflow, (int, float)) and float(hub_slider_max_overflow) <= 1.0)

            # Mutate official registry so baidunetdisk is stopped -> alert banner + deeper crimson pill, then restore
            reg_raw = json.loads(installer.registry.registry_path.read_text(encoding="utf-8"))
            reg_raw["baidunetdisk"]["status"] = "stopped"
            atomic_write_json(installer.registry.registry_path, reg_raw)
            cdp.eval_js("document.getElementById('refreshBtn')?.click()")
            alert_seen = wait_u("Boolean(document.querySelector('.hg-coexistence-bar.is-alert [data-testid=\"official-app-abnormal-baidunetdisk\"]'))", 5.0)
            official_alert_ok = bool(alert_seen and cdp.eval_js("(()=>{const bar=document.querySelector('.hg-coexistence-bar.is-alert');const ab=document.querySelector('[data-testid=\"official-app-abnormal-baidunetdisk\"]');const norm=document.querySelector('[data-testid=\"official-apps-normal-trigger\"] [data-testid=\"official-apps-normal-count\"]');if(!bar||!ab||!norm)return false;const bs=getComputedStyle(bar),abs=getComputedStyle(ab);return bs.backgroundImage==='none' && abs.backgroundImage==='none' && (ab.textContent||'').includes('异常：百度网盘') && (norm.textContent||'').trim()==='+1';})()"))
            snap("01a_pc_app_hub_official_alert_light", "pc_xiaomi_app")
            reg_raw["baidunetdisk"]["status"] = "running"
            atomic_write_json(installer.registry.registry_path, reg_raw)
            cdp.eval_js("document.getElementById('refreshBtn')?.click()")
            wait_u("Boolean(!document.querySelector('.hg-coexistence-bar.is-alert') && document.querySelector('[data-testid=\"official-apps-normal-trigger\"] [data-testid=\"official-apps-normal-count\"]')?.textContent?.trim()==='+2')", 5.0)
            official_monitor_ok = bool(official_popover_closed and official_alert_ok)

            cdp.eval_js("document.querySelector('.hg-search-input')?.focus()"); cdp.call("Input.insertText", {"text": "Docker"})
            wait_u("document.querySelector('.hg-search-input')?.value === 'Docker' && Boolean(document.querySelector('.hg-search-clear'))", 5.0)
            snap("01_pc_app_hub_light", "pc_xiaomi_app", full=True)
            cdp.eval_js("document.querySelector('.hg-search-clear')?.click()"); set_theme("dark")
            check_menu_keys("hubMoreMenuBtn", lambda: set_env(844, 390, 1.25, False, "dark"))
            set_env(1280, 800, 1.25, False, "dark")
            cdp.eval_js("document.getElementById('hubMoreMenuBtn')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"hg-hub-more-menu\"]'))", 5.0)
            hub_menu_theme_ok = bool(cdp.eval_js("(()=>{const m=document.querySelector('[data-testid=\"hg-hub-more-menu\"]');if(!m)return false;const btns=[...m.querySelectorAll('.hg-theme-switch button')];const th=m.querySelector('.hg-theme-switch .hg-sliding-thumb');return btns.length===3 && btns.every((b)=>Boolean(b.querySelector('svg')) && (b.textContent||'').trim()==='') && Boolean(th && th.getBoundingClientRect().width>=20);})()"))
            cdp.eval_js("document.getElementById('diagnosticsBtn')?.click()")
            diag_open_ok = wait_u("Boolean(document.querySelector('[data-testid=\"hg-diagnostics-preview\"]'))", 5.0)
            # V3 diagnostics replaced the include-logs checkbox with a scoped AdaptivePicker.
            # Exercise the new path rather than simply checking that the dialog opens.
            diag_overview_ok = bool(diag_open_ok and cdp.eval_js("""(()=>{
                const modal=document.querySelector('[data-testid="hg-diagnostics-modal"]');
                const dlg=modal?.closest('[role="dialog"]');
                const picker=modal?.querySelector('button.hg-picker-trigger[aria-label="导出范围"]');
                const rect=picker?.getBoundingClientRect();
                const download=dlg?.querySelector('[data-testid="hg-diagnostics-download-btn"]');
                const copy=[...(dlg?.querySelectorAll('button')||[])].find(b=>b.textContent?.trim()==='复制当前页 JSON');
                if(!picker || picker.disabled || !rect || rect.width<34 || rect.height<34
                    || !picker.textContent?.includes('系统概况（不含日志）') || !download || download.disabled
                    || download.textContent?.trim()!=='下载诊断 ZIP' || !copy || copy.disabled) return false;
                const report=JSON.parse(modal.querySelector('[data-testid="hg-diagnostics-preview"]').textContent);
                return report.schemaVersion===3 && report.scope.kind==='overview' && report.scope.pluginIds.length===0
                    && report.logs.enabled===false && report.logs.entries.length===0;
            })()"""))
            cdp.eval_js("""document.querySelector('[data-testid="hg-diagnostics-modal"] button.hg-picker-trigger[aria-label="导出范围"]')?.click()""")
            wait_u("""Boolean(document.querySelector('[role="listbox"][aria-label="选择导出范围"] [role="option"]'))""", 5.0)
            diag_scope_picker_ok = bool(cdp.eval_js("""(()=>{
                const choices=[...document.querySelectorAll('[role="listbox"][aria-label="选择导出范围"] [role="option"]')];
                const labels=choices.map(b=>b.querySelector('.hg-picker-option-primary')?.textContent?.trim());
                const i=labels.indexOf('指定插件（含日志）');
                if(i<0 || labels.length!==3 || !labels.includes('系统概况（不含日志）')
                    || !labels.includes('全部（含日志）')) return false;
                choices[i].click(); return true;
            })()"""))
            wait_u("""Boolean(document.getElementById('diag-scope-pcbackup') && document.getElementById('diag-scope-dockerctl'))""", 5.0)
            diag_empty_scope_ok = bool(cdp.eval_js("""(()=>{
                const inputs=['dockerctl','pcbackup'].map(id=>document.getElementById('diag-scope-'+id));
                const download=document.querySelector('[data-testid="hg-diagnostics-download-btn"]');
                return Boolean(download?.disabled) && !document.querySelector('[data-testid="hg-diagnostics-preview"]')
                    && inputs.every(inp=>{
                        const box=inp?.parentElement?.querySelector('.hg-check-box'), rect=box?.getBoundingClientRect();
                        return inp && !inp.disabled && !inp.checked && rect && rect.width>=16 && rect.height>=16;
                    });
            })()"""))
            # Each checkbox must remain selectable before generating; multi-selection must not trigger intermediate captures.
            for pid in ("dockerctl", "pcbackup"):
                cdp.eval_js(f"document.getElementById('diag-scope-{pid}')?.click()")
                wait_u(f"Boolean(document.getElementById('diag-scope-{pid}')?.checked)", 5.0)
            diag_generate_ok = bool(cdp.eval_js("""(()=>{
                const modal=document.querySelector('[data-testid="hg-diagnostics-modal"]');
                const download=document.querySelector('[data-testid="hg-diagnostics-download-btn"]');
                const generate=[...(modal?.querySelectorAll('button')||[])].find(b=>b.textContent?.trim()==='生成预览');
                if(!download?.disabled || modal?.querySelector('[data-testid="hg-diagnostics-preview"]')
                    || !generate || generate.disabled) return false;
                generate.click(); return true;
            })()"""))
            diag_scoped_open_ok = wait_u("""Boolean(document.querySelector('[data-testid="hg-diagnostics-preview"]'))""", 5.0)
            diag_scoped_ok = bool(diag_scoped_open_ok and cdp.eval_js("""(()=>{
                const modal=document.querySelector('[data-testid="hg-diagnostics-modal"]');
                const dlg=modal?.closest('[role="dialog"]');
                const download=dlg?.querySelector('[data-testid="hg-diagnostics-download-btn"]');
                const copy=[...(dlg?.querySelectorAll('button')||[])].find(b=>b.textContent?.trim()==='复制当前页 JSON');
                const report=JSON.parse(modal.querySelector('[data-testid="hg-diagnostics-preview"]').textContent);
                const expected='dockerctl,pcbackup';
                return report.schemaVersion===3 && report.scope.kind==='plugins' && report.logs.enabled===true
                    && report.options.windowMinutes===60 && [...report.scope.pluginIds].sort().join(',')===expected
                    && report.plugins.packages.map(p=>p.id).sort().join(',')===expected
                    && report.logs.sources.map(source=>source.id).sort().join(',')===expected
                    && !('host' in report) && !('preflight' in report)
                    && download && !download.disabled && download.textContent?.trim()==='下载诊断 ZIP'
                    && copy && !copy.disabled;
            })()"""))
            esc()
            diag_closed_ok = wait_u("""Boolean(!document.querySelector('[data-testid="hg-diagnostics-modal"]'))""", 5.0)
            hub_more_menu_ok = bool(hub_menu_btn_geometry_ok and hub_menu_theme_ok and diag_overview_ok
                                    and diag_scope_picker_ok and diag_empty_scope_ok and diag_generate_ok
                                    and diag_scoped_ok and diag_closed_ok)
            # Verify modal backdrop blur stays strictly bounded inside a smaller, offset desktop child window even after scrolling.
            cdp.eval_js("""(()=>{
                const mv = document.getElementById('marketView');
                const sc = document.querySelector('.hg-app-shell[data-host-channel="desktop_micro_app"] > .hg-desktop-scrollport');
                if (mv) {
                    mv.style.margin = '48px 0 0 72px';
                    mv.style.width = '780px';
                    mv.style.height = '420px';
                    mv.style.overflow = 'hidden';
                }
                if (sc) sc.scrollTop = 180;
            })()""")
            wait_u("""(()=>{
                const sh = document.querySelector('.hg-app-shell[data-host-channel="desktop_micro_app"]');
                if (!sh) return false;
                const r = sh.getBoundingClientRect();
                return Math.abs(r.left - 72) <= 2 && Math.abs(r.top - 48) <= 2
                    && Math.abs(r.width - 780) <= 2 && Math.abs(r.height - 420) <= 2;
            })()""", 5.0)
            choose_menu_item("hubMoreMenuBtn", "diagnosticsBtn")
            wait_u("Boolean(document.querySelector('[data-testid=\"hg-diagnostics-preview\"]') && document.querySelector('.hg-modal-backdrop'))", 5.0)
            desktop_blur_contained_ok = bool(cdp.eval_js("""(()=>{
                const sh = document.querySelector('.hg-app-shell[data-host-channel="desktop_micro_app"]');
                const sc = sh?.querySelector(':scope > .hg-desktop-scrollport');
                const bd = document.querySelector('.hg-modal-backdrop');
                const dlg = bd?.querySelector('.hg-modal-dialog');
                if (!sh || !sc || !bd || !dlg) return false;
                const cs = getComputedStyle(bd);
                const bf = cs.backdropFilter || cs.webkitBackdropFilter || '';
                const sr = sh.getBoundingClientRect(), br = bd.getBoundingClientRect(), dr = dlg.getBoundingClientRect();
                const boundsMatch = Math.abs(br.left - sr.left) <= 2 && Math.abs(br.top - sr.top) <= 2
                    && Math.abs(br.right - sr.right) <= 2 && Math.abs(br.bottom - sr.bottom) <= 2;
                const dialogInside = dr.left >= sr.left - 2 && dr.top >= sr.top - 2
                    && dr.right <= sr.right + 2 && dr.bottom <= sr.bottom + 2;
                return bf.includes('blur(') && boundsMatch && dialogInside && sc.style.overflowY === 'hidden';
            })()"""))
            esc()
            wait_u("Boolean(!document.querySelector('[data-testid=\"hg-diagnostics-modal\"]'))", 5.0)
            cdp.eval_js("""(()=>{
                const mv = document.getElementById('marketView');
                const sc = document.querySelector('.hg-app-shell[data-host-channel="desktop_micro_app"] > .hg-desktop-scrollport');
                if (mv) {
                    mv.style.removeProperty('margin');
                    mv.style.removeProperty('width');
                    mv.style.removeProperty('height');
                    mv.style.removeProperty('overflow');
                }
                if (sc) sc.scrollTop = 0;
            })()""")
            wait_u("""(()=>{
                const sh = document.querySelector('.hg-app-shell[data-host-channel="desktop_micro_app"]');
                if (!sh) return false;
                const r = sh.getBoundingClientRect();
                return Math.abs(r.left) <= 2 && Math.abs(r.top) <= 2 && Math.abs(r.height - window.innerHeight) <= 2;
            })()""", 5.0)
            desktop_micro_app_scroll_ok = bool(desktop_micro_app_scroll_ok and desktop_blur_contained_ok)
            def position_card(top: int) -> None:
                cdp.eval_js(f"""(() => {{
                    const button = document.getElementById('hg-card-menu-trigger-dockerctl');
                    const sc = button.closest('.hg-desktop-scrollport');
                    sc.scrollTop += button.getBoundingClientRect().top - {top};
                }})()""")
            position_card(580)
            check_menu_keys("hg-card-menu-trigger-dockerctl", lambda: position_card(128))
            choose_menu_item("hg-card-menu-trigger-dockerctl", "hg-uninstall-trigger-dockerctl")
            wait_u("Boolean(document.querySelector('[role=dialog]'))")
            snap("02_pc_app_uninstall_modal_dark", "pc_xiaomi_app"); esc()

            dm_b.ups.on_battery = False
            cdp.eval_js("document.querySelector('.hg-plugin-card[data-plugin-id=\"devicemanager\"] .hg-btn-open-main')?.click()")
            wait_u("Boolean(document.getElementById('managedPluginView')?.shadowRoot?.querySelector('#drivesList')?.textContent.includes('WDC'))")
            wait_for_brand_logo(in_shadow=True)
            set_theme("light")
            cdp.eval_js("(()=>{const s=document.getElementById('managedPluginView')?.shadowRoot?.querySelector('.hg-chart-svg');if(s){const r=s.getBoundingClientRect();s.dispatchEvent(new MouseEvent('click',{bubbles:true,clientX:r.right-4,clientY:r.top+r.height/2}));}})()")
            wait_u("Boolean(document.getElementById('managedPluginView')?.shadowRoot?.querySelector('.hg-chart-popover'))", 5.0)
            snap("03_pc_app_shadow_dm_normal_light", "pc_xiaomi_app", full=True)
            normal_storage_copy_ok = bool(cdp.eval_js("(()=>{const sr=document.getElementById('managedPluginView')?.shadowRoot;const sto=sr?.querySelector('#storageBar')?.closest('.hg-dm-metric-card')?.textContent||'';return sto.includes('存储空间将满') && !sto.includes('负载偏高');})()"))
            popover_shown_ok = bool(cdp.eval_js("(()=>{const sr=document.getElementById('managedPluginView')?.shadowRoot;const pop=sr?.querySelector('.hg-chart-popover');const well=sr?.querySelector('.hg-chart-recessed-well');if(!sr||!pop||!well||sr.querySelector('.hg-chart-unpin-btn')||sr.querySelector('.hg-theme-switch'))return false;const pr=pop.getBoundingClientRect(),wr=well.getBoundingClientRect();return pr.width>20&&pr.height>20&&pr.left>=wr.left-2&&pr.right<=wr.right+2;})()"))
            cdp.eval_js("(()=>{const sr=document.getElementById('managedPluginView')?.shadowRoot;const out=sr?.querySelector('.hg-dm-panel-title');if(out){out.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true,composed:true}));out.dispatchEvent(new MouseEvent('click',{bubbles:true}));}})()")
            popover_dismissed_ok = bool(wait_u("Boolean(!document.getElementById('managedPluginView')?.shadowRoot?.querySelector('.hg-chart-popover'))", 5.0))
            chart_popover_ok = bool(popover_shown_ok and popover_dismissed_ok)

            dm_b.ups.on_battery = True
            cdp.eval_js("document.getElementById('managedPluginView')?.shadowRoot?.getElementById('refreshBtn')?.click()")
            wait_u("Boolean(document.getElementById('managedPluginView')?.shadowRoot?.querySelector('.hg-ups-countdown-box'))", 5.0)
            set_theme("dark")
            snap("04_pc_app_shadow_dm_ups_emergency_dark", "pc_xiaomi_app", full=True)
            dm_b.ups.on_battery = False
            dm_b.high_pressure = True
            set_theme("light")
            cdp.eval_js("document.getElementById('managedPluginView')?.shadowRoot?.getElementById('refreshBtn')?.click()")
            wait_u("Boolean((document.getElementById('managedPluginView')?.shadowRoot?.getElementById('cpuValue')?.textContent||'').includes('93.4%'))", 5.0)
            snap("04a_pc_app_shadow_dm_high_usage_light", "pc_xiaomi_app", full=True)
            high_pressure_copy_ok = bool(cdp.eval_js("(()=>{const sr=document.getElementById('managedPluginView')?.shadowRoot;if(!sr)return false;const cpu=sr.querySelector('#cpuBar')?.closest('.hg-dm-metric-card')?.textContent||'';const mem=sr.querySelector('#memBar')?.closest('.hg-dm-metric-card')?.textContent||'';const sto=sr.querySelector('#storageBar')?.closest('.hg-dm-metric-card')?.textContent||'';return cpu.includes('高负载告警') && mem.includes('内存占用偏高') && sto.includes('存储空间告急') && !sto.includes('高负载告警');})()"))
            dm_b.high_pressure = False
            dm_b.ups.on_battery = True
            cdp.eval_js("document.getElementById('managedPluginView')?.shadowRoot?.getElementById('returnToMarket')?.click()")
            wait_u("Boolean(document.getElementById('managedPluginView')?.hidden && !document.getElementById('marketView')?.hidden)", 5.0)

            set_theme("light")
            cdp.eval_js("document.querySelector('.hg-plugin-card[data-plugin-id=\"dockerctl\"] .hg-btn-open-main')?.click()")
            inline_ok = wait_u("Boolean(!document.getElementById('managedPluginView')?.shadowRoot?.querySelector('iframe.managed-plugin-frame') && document.getElementById('managedPluginView')?.shadowRoot?.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-trigger\"]'))")
            wait_for_brand_logo(in_shadow=True)
            single_topbar = bool(inline_ok and cdp.eval_js("Boolean(document.getElementById('managedPluginView')?.shadowRoot && !document.getElementById('managedPluginView').shadowRoot.querySelector('.managed-plugin-bar') && document.getElementById('managedPluginView').shadowRoot.querySelector('[data-return-to-market]'))"))
            snap("05_pc_app_inline_dockerctl_light", "pc_xiaomi_app")
            cdp.eval_js("document.getElementById('managedPluginView')?.shadowRoot?.querySelector('[data-return-to-market]')?.click()")
            return_closed = wait_u("Boolean(document.getElementById('managedPluginView')?.hidden && !document.getElementById('marketView')?.hidden)", 6.0)

            cdp.eval_js("document.querySelector('.hg-plugin-card[data-plugin-id=\"nvr\"] .hg-btn-open-main')?.click()")
            nvr_shadow_ok = wait_u("Boolean(!document.getElementById('managedPluginView')?.shadowRoot?.querySelector('iframe.managed-plugin-frame') && document.getElementById('managedPluginView')?.shadowRoot?.querySelector('[data-testid=\"nvr-workbench\"]'))", 6.0)
            # A floating desktop child window resizes without resizing the Chromium viewport.
            host = "document.getElementById('managedPluginView')"
            for height in (290, 460):
                cdp.eval_js(f"{host}.style.height = '{height}px'; {host}.style.overflow = 'hidden'")
                fits_host = wait_u(f"""(() => {{
                    const host = {host}, sc = host.shadowRoot.querySelector('[data-hg-scroll-container]');
                    if (!sc || Math.abs(sc.clientHeight - host.clientHeight) > 1) return false;
                    sc.scrollTop = sc.scrollHeight;
                    return sc.querySelector('main').getBoundingClientRect().bottom <= host.getBoundingClientRect().bottom + 1;
                }})()""", 3.0)
                desktop_micro_app_scroll_ok = desktop_micro_app_scroll_ok and fits_host
            cdp.eval_js(f"{host}.style.removeProperty('height'); {host}.style.removeProperty('overflow')")
            snap("05a_pc_app_inline_nvr_light", "pc_xiaomi_app")
            cdp.eval_js("document.getElementById('managedPluginView')?.shadowRoot?.querySelector('[data-return-to-market]')?.click()")
            return_closed = bool(return_closed and wait_u("Boolean(document.getElementById('managedPluginView')?.hidden && !document.getElementById('marketView')?.hidden)", 6.0))

            # ENV 2: Mobile Xiaomi App WebView
            set_env(360, 780, 3.0, True, "light")
            nav(f"http://127.0.0.1:{gw_p}/plugin/10001/pluginhub/index.html", "#pluginGrid"); set_theme("light")
            wait_for_market_icons()
            snap("06_mobile_app_360_hub_light", "mobile_xiaomi_app", full=True)

            set_env(390, 844, 3.0, True, "dark")
            lazy_delayed_cancel_ok, lazy_404_market_ok = verify_lazy_modal_resilience(
                cdp, gw_srv, gw_p, nav, wait_u, press, esc
            )
            nav(f"http://127.0.0.1:{gw_p}/plugin/10001/pluginhub/apps/devicemanager/index.html", "#drivesList"); set_theme("dark")
            wait_u("Boolean(document.querySelector('.hg-ups-countdown-box'))", 5.0)
            wait_for_brand_logo()
            snap("07_mobile_app_390_dm_ups_dark", "mobile_xiaomi_app", full=True)

            # ENV 3: Desktop Chromium LAN Direct + Standalone Workbenches
            set_env(1440, 900, 1.0, False, "light")
            nav(f"http://127.0.0.1:{lan_p}/", ".hg-lan-auth-card"); set_theme("light")
            cdp.eval_js("document.documentElement.classList.add('no-backdrop-blur');")
            snap("08_desktop_chromium_lan_login_light", "desktop_chromium")
            cdp.eval_js("document.documentElement.classList.remove('no-backdrop-blur');")
            cdp.eval_js("(()=>{const u=document.getElementById('lan-user-id');if(u){u.focus();u.select();}})()")
            cdp.call("Input.insertText", {"text": "u10001"})
            cdp.eval_js("document.getElementById('lan-password')?.focus()"); cdp.call("Input.insertText", {"text": password})
            cdp.eval_js("document.querySelector('.hg-lan-auth-card form button[type=\"submit\"]')?.click()")
            wait_u("Boolean(document.getElementById('pluginGrid'))", 10.0)
            wait_for_market_icons()
            choose_menu_item("hubMoreMenuBtn", "diagnosticsBtn")
            verify_lan_diagnostics_zip(cdp, f"http://127.0.0.1:{lan_p}/", root / "diag-downloads", wait_u)
            esc()
            choose_menu_item("hubMoreMenuBtn", "changeLanPasswordBtn")
            wait_u("Boolean(document.getElementById('new-lan-password'))", 5.0)
            snap("08a_desktop_chromium_lan_reset_light", "desktop_chromium")
            cdp.eval_js("document.querySelector('.hg-lan-auth-card button[type=\"button\"]')?.click()")
            wait_u("Boolean(document.getElementById('pluginGrid'))", 5.0)
            topbar_left_before = float(cdp.eval_js("document.querySelector('.hg-topbar-inner')?.getBoundingClientRect().left ?? -1"))
            choose_menu_item("hubMoreMenuBtn", "diagnosticsBtn")
            wait_u("Boolean(document.querySelector('[data-testid=\"hg-diagnostics-preview\"]'))", 5.0)
            modal_blur_and_jitter_ok = bool(cdp.eval_js(f"(()=>{{const bd=document.querySelector('.hg-modal-backdrop');const tb=document.querySelector('.hg-topbar-inner');if(!bd||!tb)return false;const cs=getComputedStyle(bd);const bf=(cs.backdropFilter||cs.webkitBackdropFilter||'');const leftAfter=tb.getBoundingClientRect().left;return bf.includes('blur(') && Math.abs(leftAfter-({topbar_left_before!r}))<=0.5;}})()"))
            esc()
            wait_u("Boolean(!document.querySelector('[data-testid=\"hg-diagnostics-modal\"]'))", 5.0)

            verify_update_check_focus(cdp, wait_u, press)

            # Verify simplified plugin info modal and storage breakdown
            choose_menu_item("hg-card-menu-trigger-dockerctl", "hg-plugin-info-trigger-dockerctl")
            wait_u("Boolean(document.querySelector('[data-testid=\"hg-storage-toggle-dockerctl\"]'))", 5.0)
            plugin_info_pre_ok = bool(cdp.eval_js("""(()=>{const dlg=document.querySelector('[data-testid="hg-plugin-info-modal-dockerctl"]')?.closest('[role="dialog"]');if(!dlg)return false;const txt=dlg.textContent||'';const sub=dlg.querySelector('.hg-storage-sub')?.textContent?.trim()||'';return txt.includes('未固定') && !txt.includes('可通过「···」菜单固定') && sub==='点击查看明细';})()"""))
            cdp.eval_js("document.querySelector('[data-testid=\"hg-storage-toggle-dockerctl\"]')?.click()")
            wait_u("Boolean(document.querySelector('.hg-storage-breakdown'))", 5.0)
            plugin_info_storage_ok = bool(plugin_info_pre_ok and cdp.eval_js("document.querySelectorAll('.hg-storage-path').length === 0"))
            esc()
            wait_u("Boolean(!document.querySelector('[data-testid=\"hg-plugin-info-modal-dockerctl\"]'))", 5.0)

            # Verify pin icon placement below plugin icon and toast-only feedback (no top dismissible card)
            choose_menu_item("hg-card-menu-trigger-dockerctl", "hg-projection-toggle-dockerctl")
            wait_u("Boolean(document.querySelector('[data-testid=\"hg-pinned-badge-dockerctl\"]'))", 6.0)
            pinned_ok = bool(cdp.eval_js("""(() => {
                const card = document.querySelector('.hg-plugin-card[data-plugin-id="dockerctl"]');
                const icon = card?.querySelector('.hg-plugin-icon-wrap')?.getBoundingClientRect();
                const pin = card?.querySelector('[data-testid="hg-pinned-badge-dockerctl"]');
                const shield = card?.querySelector('.hg-signature-badge');
                const toast = document.getElementById('toastBanner');
                if (!icon || !pin?.querySelector('svg') || !shield?.querySelector('svg') || !toast) return false;
                const p = pin.getBoundingClientRect(), s = shield.getBoundingClientRect();
                const centered = Math.abs((s.left + p.right) / 2 - (icon.left + icon.right) / 2) <= 1.5;
                const sameRow = Math.abs(p.top - s.top) <= 1.5 && s.right <= p.left;
                const belowIcon = Math.min(p.top, s.top) >= icon.bottom - 1;
                const noTopCard = !document.querySelector('[data-testid="hub-operation-card-dockerctl"], [data-testid="hub-operations-strip"]');
                const toastOk = !toast.hidden && toast.textContent.includes('已固定');
                return centered && sameRow && belowIcon && noTopCard && toastOk && !card.textContent.includes('原生入口已固定');
            })()"""))
            snap("08b_desktop_chromium_hub_pinned_light", "desktop_chromium")
            choose_menu_item("hg-card-menu-trigger-dockerctl", "hg-projection-toggle-dockerctl")
            wait_u("Boolean(!document.querySelector('[data-testid=\"hg-pinned-badge-dockerctl\"]'))", 6.0)
            unpinned_ok = bool(cdp.eval_js("""(() => {
                const shield = document.querySelector('[data-plugin-id="dockerctl"] .hg-signature-badge svg');
                const toast = document.getElementById('toastBanner');
                const noTopCard = !document.querySelector('[data-testid="hub-operation-card-dockerctl"], [data-testid="hub-operations-strip"]');
                return Boolean(shield && toast && !toast.hidden && toast.textContent.includes('已取消') && noTopCard);
            })()"""))
            pinned_indicator_toast_ok = bool(pinned_ok and unpinned_ok)

            nav(app_url("dockerctl"), "[data-testid='docker-restart-picker-jellyfin-hw-trigger']"); set_theme("light")
            wait_for_brand_logo()
            snap("09_desktop_chromium_docker_light", "desktop_chromium", full=True)
            # Even with border:none the computed color can remain opaque.
            border_detected = cdp.eval_js("""(() => {
                const picker = document.querySelector('.hg-docker-container-row .hg-picker-trigger:not(:disabled)');
                const saved = picker.style.cssText;
                try {
                    picker.style.transition = 'none';
                    picker.style.border = 'none';
                    return (""" + AUDIT_PROBE_JS + """).innerChecks.restartPickerContrast?.hasSubtleBorder;
                } finally { picker.style.cssText = saved; }
            })()""")
            if border_detected is not False:
                raise AssertionError("Docker restart picker probe did not reject border:none")
            dk_btn_and_slider_ok = bool(cdp.eval_js("(()=>{if(document.querySelector('.hg-theme-switch'))return false;const bs=[...document.querySelectorAll('.hg-btn:not(.hg-btn-ghost)')];const th=document.querySelector('.hg-segmented .hg-sliding-thumb');const tab=document.querySelector('[data-testid=\"docker-tab-compose\"]');if(!bs.length||!th||!tab)return false;const hasOptics=bs.every((el)=>{const s=getComputedStyle(el);return s.backgroundImage.includes('gradient') && s.boxShadow!=='none' && s.backgroundColor!=='rgba(0, 0, 0, 0)';});tab.click();return hasOptics && th.getBoundingClientRect().width>20;})()"))
            wait_u("Boolean((() => { const th = document.querySelector('.hg-segmented .hg-sliding-thumb'); return th && th.style.transform.includes('translate3d(') && th.getBoundingClientRect().left > 40; })())", 5.0)
            wait_animations(".hg-segmented .hg-sliding-thumb", timeout=1.0)
            dk_slider_moved = bool(cdp.eval_js("(()=>{const th=document.querySelector('.hg-segmented .hg-sliding-thumb');return Boolean(th && th.style.transform.includes('translate3d(') && th.getBoundingClientRect().left > 40);})()"))

            cdp.eval_js("""document.querySelector('[data-testid="docker-tab-images"]').click()""")
            wait_u("""Boolean(document.querySelector('[data-testid="docker-image-row-jellyfin/jellyfin"]'))""")
            cdp.eval_js("""document.querySelector('[data-testid="docker-images-view"] input').focus()""")
            cdp.call("Input.insertText", {"text": "alpine:latest"})
            cdp.eval_js("""document.querySelector('[data-testid="docker-pull-image-btn"]').click()""")
            wait_u("""Boolean(document.querySelector('[data-testid="hg-notification-badge"]'))""")
            cdp.eval_js("""document.querySelector('[data-testid="hg-notification-bell-btn"]')?.click()""")
            wait_u("""Boolean(document.querySelector('[data-testid="hg-notification-panel"] [data-testid="docker-pull-operation-card"]'))""")
            esc()
            wait_u("""Boolean(!document.querySelector('[data-testid="hg-notification-panel"]'))""")
            finish_pull.set()
            wait_u("""Boolean(document.querySelector('[data-testid="docker-image-row-alpine"]'))""")

            cdp.eval_js("""document.querySelector('[data-testid="docker-tab-volumes"]').click()""")
            wait_u("""Boolean(document.querySelector('[data-testid="docker-volume-row-miot_data"]') && document.querySelector('[data-testid="docker-network-row-miot_internal"]'))""", 6.0)
            dk_topo_guards_ok = bool(cdp.eval_js("""(()=>{const pm=document.querySelector('[data-testid="docker-volume-remove-miot_data"]');const pn=document.querySelector('[data-testid="docker-network-remove-miot_internal"]');const uv=document.querySelector('[data-testid="docker-volume-remove-unused_cache"]');const un=document.querySelector('[data-testid="docker-network-remove-media_net"]');return Boolean(pm?.disabled && pn?.disabled && uv && !uv.disabled && un && !un.disabled);})()"""))
            cdp.eval_js("""document.querySelector('[data-testid="docker-open-create-volume-btn"]')?.click()""")
            wait_u("""Boolean(document.querySelector('[data-testid="docker-create-volume-dialog"]'))""", 5.0)
            cdp.eval_js("""document.querySelector('[data-testid="docker-create-volume-name-input"]')?.focus()""")
            cdp.call("Input.insertText", {"text": "smoke_vol"})
            cdp.eval_js("""document.querySelector('[data-testid="docker-create-volume-submit-btn"]')?.click()""")
            dk_vol_created_ok = wait_u("""Boolean(document.querySelector('[data-testid="docker-volume-row-smoke_vol"]') && !document.querySelector('[data-testid="docker-create-volume-dialog"]'))""", 6.0)
            snap("09a_desktop_chromium_docker_volumes_light", "desktop_chromium", full=True)
            cdp.eval_js("""document.querySelector('[data-testid="docker-volume-remove-smoke_vol"]')?.click()""")
            wait_u("""Boolean(document.querySelector('[data-testid="docker-remove-topology-dialog"]'))""", 5.0)
            cdp.eval_js("""document.querySelector('[data-testid="docker-remove-topology-confirm-btn"]')?.click()""")
            dk_vol_removed_ok = wait_u("""Boolean(!document.querySelector('[data-testid="docker-volume-row-smoke_vol"]') && !document.querySelector('[data-testid="docker-remove-topology-dialog"]'))""", 6.0)
            cdp.eval_js("document.querySelector('[data-testid=docker-volume-remove-unused_cache]').click()")
            confirm = "document.querySelector('[data-testid=docker-remove-topology-confirm-btn]')"
            wait_u(f"{confirm} && !{confirm}.disabled")
            cache_attached.set()
            cdp.eval_js(f"{confirm}.click()")
            wait_u(f"{confirm}?.disabled && {confirm}.textContent === '确认删除' && "
                   "document.querySelector('[data-testid=docker-remove-topology-dialog] .hg-modal-info-box')?.textContent.includes('jellyfin-hw')")
            esc()
            cdp.eval_js("document.getElementById('docker-open-create-network-btn').click()")
            wait_u("Boolean(document.getElementById('docker-create-network-name-input'))")
            for field, value in (("name", "smoke_net"), ("subnet", "172.29.8.0/24"), ("gateway", "172.29.8.1")):
                cdp.eval_js(f"document.getElementById('docker-create-network-{field}-input').focus()")
                cdp.call("Input.insertText", {"text": value})
            cdp.eval_js("document.querySelector('[data-testid=docker-create-network-submit-btn]').click()")
            net_row = "document.querySelector('[data-testid=docker-network-row-smoke_net]')"
            wait_u(f"{net_row}?.textContent.includes('172.29.8.1')")
            cdp.eval_js("document.querySelector('[data-testid=docker-network-remove-smoke_net]').click()")
            wait_u("Boolean(document.querySelector('[data-testid=docker-remove-topology-dialog]'))")
            cdp.eval_js("document.querySelector('[data-testid=docker-remove-topology-confirm-btn]').click()")
            net_removed = wait_u(f"!{net_row} && !document.querySelector('[data-testid=docker-remove-topology-dialog]')")
            docker_volumes_networks_ok = bool(dk_topo_guards_ok and dk_vol_created_ok and dk_vol_removed_ok and net_removed)

            nav(app_url("webdav"), "[data-testid='webdav-saved-tasks'] [data-testid^='webdav-task-row-']"); set_theme("light")
            wait_for_brand_logo()
            cdp.eval_js("document.getElementById('webdav-open-task-modal-btn')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"webdav-task-modal\"]'))", 5.0)
            wd_slider_ok = bool(cdp.eval_js("(()=>{const seg=document.querySelector('[data-testid=\"webdav-direction-segmented\"]');const th=seg?.querySelector('.hg-sliding-thumb');const dl=seg?.querySelector('[data-testid=\"webdav-direction-download\"]');if(!seg||!th||!dl)return false;dl.click();return th.getBoundingClientRect().width>30;})()"))
            wait_u("Boolean(document.querySelector('[data-testid=\"webdav-direction-segmented\"] .hg-sliding-thumb')?.style.transform.includes('translate3d('))", 5.0)
            wait_animations('[data-testid="webdav-direction-segmented"] .hg-sliding-thumb', timeout=1.0)
            wd_slider_moved = bool(wd_slider_ok and cdp.eval_js("(()=>{const th=document.querySelector('[data-testid=\"webdav-direction-segmented\"] .hg-sliding-thumb');return Boolean(th && th.style.transform.includes('translate3d('));})()"))
            cdp.eval_js("document.querySelector('[data-testid=\"webdav-direction-upload\"]')?.click()")
            wait_animations('[data-testid="webdav-direction-segmented"] .hg-sliding-thumb', timeout=1.0)
            cdp.eval_js("document.getElementById('webdav-select-nas-dir-btn')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"folder-browser-breadcrumbs\"]') && document.querySelector('[data-testid=\"folder-browser-refresh-btn\"]:not(:disabled)'))", 6.0)
            field = "document.querySelector('input[aria-label=新建子目录名称]')"
            cdp.eval_js(f"{field}.focus()")
            cdp.call("Input.insertText", {"text": "A/B"})
            wait_u(f"""(() => {{
                const el = {field}, error = document.getElementById(el.getAttribute('aria-describedby'));
                return el.getAttribute('aria-invalid') === 'true' && error?.getAttribute('role') === 'alert'
                    && error.textContent.trim().length > 0;
            }})()""")
            cdp.eval_js(f"{field}.select()")
            cdp.call("Input.insertText", {"text": "valid"})
            wait_u(f"{field}.getAttribute('aria-invalid') === 'false' && !{field}.hasAttribute('aria-describedby')")
            # If opened in a child folder, navigate up to root first; wait until directory fetch settles before inspecting/clicking
            if cdp.eval_js("Boolean(document.querySelector('[data-testid=\"folder-browser-up-btn\"]:not(:disabled)'))"):
                cdp.eval_js("document.querySelector('[data-testid=\"folder-browser-up-btn\"]')?.click()")
                wait_u("Boolean(document.querySelector('[data-testid=\"folder-browser-refresh-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-browser-up-btn\"]')?.disabled && document.querySelector('[data-testid=\"folder-item-/nas/pool0/u10001/data/Photos\"]:not(:disabled)'))", 5.0)
            wait_u("Boolean(document.querySelector('[data-testid=\"folder-browser-refresh-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-item-/nas/pool0/u10001/data/Photos\"]:not(:disabled)'))", 5.0)
            fb_root_ok = bool(cdp.eval_js("Boolean(document.querySelector('[data-testid=\"folder-browser-breadcrumbs\"]') && !document.querySelector('[data-testid=\"folder-browser-selected-path\"]') && document.querySelector('[data-testid=\"folder-browser-action-bar\"]') && document.querySelector('[data-testid=\"folder-browser-up-btn\"]')?.disabled && document.querySelector('[data-testid=\"folder-browser-refresh-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-browser-copy-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-item-/nas/pool0/u10001/data/Photos\"]:not(:disabled)') && !document.querySelector('[data-testid=\"folder-item-/nas/pool0/u10001/data/Photos/2026\"]'))"))
            cdp.eval_js("document.querySelector('[data-testid=\"folder-item-/nas/pool0/u10001/data/Photos\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"folder-browser-refresh-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-browser-up-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-item-/nas/pool0/u10001/data/Photos/2026\"]:not(:disabled)'))", 5.0)
            cdp.eval_js("document.querySelector('[data-testid=\"folder-browser-up-btn\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"folder-browser-refresh-btn\"]:not(:disabled)') && document.querySelector('[data-testid=\"folder-browser-up-btn\"]')?.disabled)", 5.0)
            folder_hierarchy_ok = bool(fb_root_ok)
            snap("10_desktop_chromium_webdav_nested_modal_light", "desktop_chromium"); esc()
            nested_escape = bool(wait_u("Boolean(document.querySelector('[data-testid=\"webdav-task-modal\"]') && !document.querySelector('[data-testid=\"folder-browser-dialog\"]'))", 5.0))
            esc()
            wait_u("Boolean(!document.querySelector('[data-testid=\"webdav-task-modal\"]'))", 5.0)
            cdp.eval_js("document.querySelector('[data-testid^=\"webdav-edit-conn-\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"webdav-conn-modal\"]'))", 5.0)
            wd_edit_modal_ok = bool(cdp.eval_js("""(()=>{const dlg=document.querySelector('[data-testid="webdav-conn-modal"]');if(!dlg)return false;const txt=dlg.textContent||'';const hint=dlg.querySelector('[data-testid="webdav-conn-password-hint"]')?.textContent||'';return txt.includes('编辑远程 WebDAV 连接') && txt.includes('0600') && !txt.includes('凭据加密存储') && hint.includes('留空保持当前已保存密码不变');})()"""))
            cdp.eval_js("""(()=>{const el=document.getElementById('webdav-conn-name-input');if(el){el.focus();el.select();}})()""")
            cdp.call("Input.insertText", {"text": "家庭备份盘-已编辑"})
            snap("10a_desktop_chromium_webdav_edit_conn_light", "desktop_chromium")
            cdp.eval_js("document.querySelector('[data-testid=\"webdav-conn-save-btn\"]')?.click()")
            wd_edit_saved_ok = wait_u("""Boolean(!document.querySelector('[data-testid="webdav-conn-modal"]') && (document.body.innerText||'').includes('家庭备份盘-已编辑') && document.querySelector('[data-testid^="webdav-task-row-"]') && document.querySelector('[data-testid^="webdav-run-task-"]:not(:disabled)'))""", 6.0)
            webdav_edit_conn_ok = bool(wd_edit_modal_ok and wd_edit_saved_ok)
            cdp.eval_js("""document.querySelector('[data-testid^="webdav-run-task-"]').click()""")
            wd_running = wait_u("""document.querySelector('[data-testid^="webdav-run-task-"]')?.textContent.includes('同步中')""", 6.0)
            finish_webdav_copy.set()
            wd_finished = wait_u("""(() => {
                const row = document.querySelector('[data-testid^="webdav-task-row-"]');
                return row?.textContent.includes('刚刚完成') && !row.querySelector('[data-testid^="webdav-delete-task-"]').disabled;
            })()""", 10.0)
            webdav_auto_completion_ok = bool(wd_running and wd_finished)

            # Pure Mock UI flow regression: referenced connection -> 409 kept in modal -> cancel (0 changes);
            # delete task & connection -> row removed & keyboard focus stays in list area.
            wd_conn_del_btn_id = cdp.eval_js("document.querySelector('[data-testid^=\"webdav-delete-conn-\"]')?.id || ''")
            cdp.eval_js("document.querySelector('[data-testid^=\"webdav-delete-conn-\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"confirm-action-dialog\"]'))", 5.0)
            wd_conn_copy_ok = bool(cdp.eval_js("""(()=>{const dlg=document.querySelector('[data-testid="confirm-action-dialog"]');const txt=dlg?.textContent||'';return txt.includes('若仍有传输任务引用此连接，须先清理关联任务后才能删除') && !txt.includes('依赖该连接的传输任务将无法继续同步');})()"""))
            cdp.eval_js("document.querySelector('[data-testid=\"confirm-action-confirm-btn\"]')?.click()")
            wd_conn_in_use_ok = wait_u("""(()=>{const dlg=document.querySelector('[data-testid="confirm-action-dialog"]');const err=dlg?.querySelector('[data-testid="confirm-action-error"]');return Boolean(dlg && err?.getAttribute('role')==='alert' && (err.textContent||'').includes('先删除关联任务'));})()""", 5.0)
            cdp.eval_js("document.querySelector('[data-testid=\"confirm-action-cancel-btn\"]')?.click()")
            wd_conn_cancel_ok = wait_u(f"Boolean(!document.querySelector('[data-testid=\"confirm-action-dialog\"]') && document.getElementById({json.dumps(wd_conn_del_btn_id)}) && document.activeElement?.id === {json.dumps(wd_conn_del_btn_id)})", 5.0)
            cdp.eval_js("document.querySelector('[data-testid^=\"webdav-delete-task-\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"confirm-action-dialog\"]'))", 5.0)
            cdp.eval_js("document.querySelector('[data-testid=\"confirm-action-confirm-btn\"]')?.click()")
            wd_task_del_focus_ok = wait_u("Boolean(!document.querySelector('[data-testid=\"confirm-action-dialog\"]') && !document.querySelector('[data-testid^=\"webdav-task-row-\"]') && document.activeElement?.id === 'webdav-open-task-modal-btn')", 6.0)
            cdp.eval_js("document.querySelector('[data-testid^=\"webdav-delete-conn-\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"confirm-action-dialog\"]'))", 5.0)
            cdp.eval_js("document.querySelector('[data-testid=\"confirm-action-confirm-btn\"]')?.click()")
            wd_conn_del_focus_ok = wait_u("Boolean(!document.querySelector('[data-testid=\"confirm-action-dialog\"]') && !document.querySelector('[data-testid^=\"webdav-delete-conn-\"]') && document.activeElement?.id === 'webdav-open-conn-modal-btn')", 6.0)
            webdav_confirm_delete_ok = bool(wd_conn_copy_ok and wd_conn_in_use_ok and wd_conn_cancel_ok and wd_task_del_focus_ok and wd_conn_del_focus_ok)

            nav(app_url("qbittorrent"), "[data-testid='download-task-list'] .hg-dm-drive-card"); set_theme("dark")
            wait_u("Boolean(document.querySelector('[data-testid^=\"download-task-error-\"]'))", 6.0)
            wait_for_brand_logo()
            snap("11_desktop_chromium_download_dark", "desktop_chromium", full=True)
            dl_error_card_ok = bool(cdp.eval_js("""(()=>{const errEl=document.querySelector('[data-testid^="download-task-error-"]');const card=errEl?.closest('.hg-dl-task-card');if(!errEl||!card)return false;const badge=card.querySelector('.hg-dl-status-badge');const retryBtn=card.querySelector('[data-testid^="download-toggle-pause-"]');const txt=card.textContent||'';const matches=txt.match(/文件缺失/g)||[];return Boolean(badge && badge.textContent?.trim()==='异常' && badge.classList.contains('is-danger') && retryBtn && retryBtn.textContent?.trim()==='重试' && matches.length===1);})()"""))
            no_waiting_rate_copy_ok = bool(cdp.eval_js("!((document.body.innerText||'').includes('等待传输速率'))"))
            dl_dark_btn_ok = bool(cdp.eval_js("(()=>{if(document.querySelector('.hg-theme-switch'))return false;const bs=[...document.querySelectorAll('.hg-btn')];const th=document.querySelector('[data-testid=\"download-status-segmented\"] .hg-sliding-thumb');return Boolean(bs.length>0 && bs.every((el)=>{const s=getComputedStyle(el);return s.backgroundImage.includes('gradient') && s.boxShadow!=='none' && s.backgroundColor!=='rgba(0, 0, 0, 0)';}) && th && th.getBoundingClientRect().width>20);})()"))
            glass_buttons_ok = bool(dk_btn_and_slider_ok and dl_dark_btn_ok)
            spring_slider_ok = bool(hub_slider_ok and dk_slider_moved and wd_slider_moved)
            cdp.eval_js("document.getElementById('download-open-new-task-btn')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"download-url-input\"]'))", 5.0)
            dl_hints_ok = bool(cdp.eval_js("""(()=>{const lbl=document.querySelector('label[for="download-url-input"]')?.textContent||'';const inp=document.querySelector('[data-testid="download-url-input"]');const ph=inp?.getAttribute('placeholder')||'';return lbl.includes('magnet:?') && lbl.includes('HTTP / HTTPS') && !lbl.includes('FTP') && !lbl.includes('种子特征码') && !ph.includes('FTP');})()"""))
            draft_url = "https://example.org/pending.torrent"
            cdp.eval_js("document.getElementById('download-url-input').focus()")
            cdp.call("Input.insertText", {"text": draft_url})
            size = f"document.querySelector('[data-testid=download-task-size-{active_task['id']}]').textContent"
            previous_size = cdp.eval_js(size)
            qb_driver.downloaded_bytes += 100_000_000
            wait_u(f"{size} !== {json.dumps(previous_size)}", 10.0)
            assert cdp.eval_js("document.getElementById('download-url-input').value") == draft_url
            esc()
            download_error_state_ok = bool(dl_error_card_ok and dl_hints_ok)
            cdp.eval_js("document.querySelector('[data-testid=\"download-nat-open-modal-btn\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"download-nat-uac-checkbox\"]'))", 5.0)
            download_nat_checkbox_ok = bool(cdp.eval_js("(()=>{const inp=document.querySelector('[data-testid=\"download-nat-uac-checkbox\"]');const box=inp?.closest('label')?.querySelector('.hg-check-box');if(!box)return false;const r=box.getBoundingClientRect();const cs=getComputedStyle(box);return r.width>=16 && r.height>=16 && cs.display!=='none' && cs.visibility!=='hidden';})()"))
            esc()

            nav(app_url("115sync"), "[data-testid='cloudsync-appid-input']"); set_theme("dark")
            wait_for_brand_logo()
            cdp.eval_js("document.querySelector('[data-testid=\"cloudsync-appid-input\"]')?.focus()"); cdp.call("Input.insertText", {"text": "115-open-884210"})
            cdp.eval_js("document.querySelector('[data-testid=\"cloudsync-verify-continue-btn\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"cloudsync-qr-quiet-box\"] svg path'))", 6.0)
            snap("12_desktop_chromium_cloudsync_qr_dark", "desktop_chromium", full=True)
            gw_115.next_poll_result = {"status": "authorized", "accountId": "115-acct", "accountName": "主账号", "accessToken": "wt-tok", "refreshToken": "wt-ref"}
            cdp.eval_js("document.querySelector('[data-testid=\"cloudsync-qr-poll-btn\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"cloudsync-connected-badge\"]'))", 6.0)
            cdp.eval_js("document.getElementById('cloudsync-open-logout-modal-btn')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"cloudsync-logout-wipe-checkbox\"]'))", 5.0)

            nav(app_url("motrix"), "[data-testid='download-task-list']"); set_theme("light")
            wait_for_brand_logo(False, "/icon.png")
            mx_probe = cdp.eval_js(AUDIT_PROBE_JS)
            mx_logo_err = _brand_logo_error("motrix", mx_probe.get("innerChecks", {}).get("brandLogo") if isinstance(mx_probe, dict) else None, "/icon.png")

            nav(app_url("aliyundrivesync"), "[data-testid='cloudsync-appid-input']"); set_theme("light")
            wait_for_brand_logo(False, "/icon.svg")
            ali_probe = cdp.eval_js(AUDIT_PROBE_JS)
            ali_logo_err = _brand_logo_error("aliyundrivesync", ali_probe.get("innerChecks", {}).get("brandLogo") if isinstance(ali_probe, dict) else None, "/icon.svg")

            # ENV 4: Mobile Chromium (Wheel Picker + Mobile PCBackup)
            set_env(390, 844, 3.0, True, "light")
            nav(app_url("dockerctl"), "[data-testid='docker-tab-images']"); set_theme("light")
            cdp.eval_js("document.querySelector('[data-testid=\"docker-tab-images\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"docker-images-view\"] .hg-dm-docker-row'))", 5.0)
            mobile_docker_images_wrap_ok = bool(cdp.eval_js("""(() => {
                const panel = document.querySelector('.hg-dm-panel');
                const view = document.querySelector('[data-testid="docker-images-view"]');
                if (!panel || !view) return false;
                const pr = panel.getBoundingClientRect();
                const rows = [...view.querySelectorAll('.hg-dm-docker-row')];
                const names = [...view.querySelectorAll('.hg-dm-docker-name')];
                const metas = [...view.querySelectorAll('.hg-dm-docker-meta')];
                const hasLong = names.some((n) => (n.textContent || '').includes('registry.cn-hangzhou.aliyuncs.com/'));
                const fits = (el) => { const r = el.getBoundingClientRect(); return r.right <= pr.right + 1 && r.left >= pr.left - 1; };
                return window.innerWidth <= 390 && document.documentElement.scrollWidth <= 390 && rows.length >= 2 && hasLong && rows.every(fits) && names.every(fits) && metas.every(fits);
            })()"""))
            cdp.eval_js("document.querySelector('[data-testid=\"docker-image-sort-picker-trigger\"]')?.click()")
            sort_picker_fs_ok = picker_fills_viewport("docker-image-sort-picker")
            snap("13_mobile_chromium_wheel_picker_light", "mobile_chromium")
            cdp.eval_js("document.querySelector('[data-testid=\"docker-image-sort-picker-sheet-cancel\"]')?.click()")
            wait_u("Boolean(!document.querySelector('[data-testid=\"docker-image-sort-picker-sheet-backdrop\"]'))", 5.0)

            cdp.eval_js("document.querySelector('[data-testid=\"docker-tab-containers\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-trigger\"]'))", 5.0)
            cdp.eval_js("document.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-trigger\"]')?.click()")
            restart_picker_fullscreen = picker_fills_viewport("docker-restart-picker-jellyfin-hw")
            restart_picker_ok = restart_picker_fullscreen and bool(cdp.eval_js("""(() => {
                const title = document.querySelector('[data-testid="docker-restart-picker-jellyfin-hw-sheet"] .hg-picker-sheet-title');
                return title?.textContent?.trim() === '设置重启策略' && title.getBoundingClientRect().height <= 30;
            })()"""))
            snap("13a_mobile_chromium_restart_picker_light", "mobile_chromium")
            cdp.eval_js("document.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-sheet-cancel\"]')?.click()")
            wait_u("Boolean(!document.querySelector('[data-testid=\"docker-restart-picker-jellyfin-hw-sheet-backdrop\"]'))", 5.0)

            nav(app_url("pcbackup"), "[data-testid='pcbackup-jobs-list'] .hg-dm-drive-card"); set_theme("light")
            wait_for_brand_logo()
            snap("14_mobile_chromium_pcbackup_guidance_light", "mobile_chromium", full=True)
            pcbackup_companion_ok = bool(cdp.eval_js("Boolean(document.querySelector('[data-testid=\"pcbackup-companion-release-box\"]')?.textContent?.includes('Windows 备份伴侣') && document.querySelector('[data-testid=\"pcbackup-devices-list\"]')?.textContent?.includes('Studio-PC') && !(document.body.innerText||'').includes('免填'))"))
            cdp.eval_js("document.querySelector('[data-testid=\"pcbackup-schedule-picker-trigger\"]')?.click()")
            pcbackup_picker_fs_ok = picker_fills_viewport("pcbackup-schedule-picker")
            cdp.eval_js("document.querySelector('[data-testid=\"pcbackup-schedule-picker-sheet-cancel\"]')?.click()")
            wait_u("Boolean(!document.querySelector('[data-testid=\"pcbackup-schedule-picker-sheet-backdrop\"]'))", 5.0)
            mobile_picker_fullscreen_ok = bool(sort_picker_fs_ok and restart_picker_ok and pcbackup_picker_fs_ok)
            set_env(1440, 900, 1.0, False, "light")
            cdp.eval_js("document.querySelector('[data-testid=\"pcbackup-open-pairing-btn\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"pcbackup-pairing-dialog\"]'))", 5.0)
            cdp.eval_js("document.querySelector('[data-testid=\"pcbackup-generate-pairing-btn\"]')?.click()")
            pairing_bundle_ok = wait_u("Boolean((document.querySelector('[data-testid=\"pcbackup-pairing-bundle-text\"]')?.value||'').startsWith('XMHUB-PAIR-V1:'))", 5.0)
            pcbackup_companion_ok = bool(pcbackup_companion_ok and pairing_bundle_ok)
            esc()

            nav(app_url("nvr"), "[data-testid='nvr-workbench']"); set_theme("dark")
            wait_u("Boolean(document.querySelector('[data-testid=\"nvr-onboarding-card\"]'))", 5.0)
            cdp.eval_js("document.querySelector('[data-testid=\"nvr-add-camera-btn\"]')?.click()")
            nvr_cam_modal_open = wait_u("Boolean(document.querySelector('[data-testid=\"nvr-camera-modal\"]'))", 5.0)
            snap("15_desktop_chromium_nvr_camera_modal_dark", "desktop_chromium")
            esc()
            nvr_cam_modal_closed = wait_u("Boolean(!document.querySelector('[data-testid=\"nvr-camera-modal\"]'))", 5.0)
            cdp.eval_js("document.querySelector('[data-testid=\"nvr-tab-storage\"]')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"nvr-storage-engine-view\"]'))", 5.0)
            cdp.eval_js("document.querySelector('[data-testid=\"nvr-browse-storage-dir-btn\"]')?.click()")
            nvr_folder_open = wait_u("Boolean(document.querySelector('[data-testid=\"folder-browser-dialog\"]'))", 5.0)
            esc()
            nvr_folder_closed = wait_u("Boolean(!document.querySelector('[data-testid=\"folder-browser-dialog\"]'))", 5.0)

            # A trailing space is part of the selected library name on the NAS.
            # Keep its trimmed sibling valid so an accidental redirect would also succeed.
            (nvr_sandbox.data_root / "Recordings").mkdir()
            library = nvr_sandbox.data_root / ("Recordings " if sys.platform != "win32" else "Recordings")
            library.mkdir(exist_ok=True)
            recording_dir = f"{nvr_sandbox.default_logical_root}/{library.name}"
            cdp.eval_js("document.getElementById('nvr-browse-storage-dir-btn').click()")
            folder = f"""document.querySelector('[data-testid="folder-item-{recording_dir}"]:not(:disabled)')"""
            wait_u(f"Boolean({folder})")
            cdp.eval_js(f"{folder}.click()")
            wait_u(f"document.querySelector('.hg-folder-crumb.is-current')?.title === {json.dumps(recording_dir)}"
                   " && Boolean(document.querySelector('[data-testid=folder-browser-confirm]:not(:disabled)'))")
            cdp.eval_js("document.querySelector('[data-testid=folder-browser-confirm]').click()")
            wait_u(f"document.querySelector('[data-testid=nvr-storage-dir-input]')?.value === {json.dumps(recording_dir)}")
            cdp.eval_js("document.querySelector('[data-testid=nvr-save-storage-btn]').click()")
            wait_u("Boolean(document.querySelector('[data-testid=nvr-save-storage-btn]:not(:disabled)'))")
            if nvr_engine.recording_root() != library:
                raise AssertionError("NVR saved a different library than the selected folder")

            cdp.eval_js("document.querySelector('[data-testid=\"nvr-tab-recordings\"]')?.click()")
            nvr_recordings_ok = wait_u("Boolean(document.querySelector('[data-testid=\"nvr-recordings-view\"]'))", 5.0)
            nvr_time_inputs_ok = bool(nvr_recordings_ok and cdp.eval_js("""(() => {
              const inputs = [...document.querySelectorAll('[data-testid="nvr-recordings-view"] .hg-time-field input')]
                .filter((el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
              return inputs.length >= 6 && inputs.every((el) => { const r = el.getBoundingClientRect(); return r.width >= 24 && r.height >= 24; });
            })()"""))

            _seed_nvr_playback_fixture(nvr_engine, library)
            nav(app_url("nvr"), "[data-testid='nvr-workbench']"); set_theme("dark")
            cdp.eval_js("document.querySelector('[data-testid=\"nvr-tab-playback\"]')?.click()")
            nvr_playback_dark_ok = wait_u(
                "Boolean(document.querySelector('[data-testid=\"nvr-playback-view\"] .hg-nvr-dates-rail button[aria-pressed=\"true\"]'))",
                6.0,
            )
            snap("15a_desktop_chromium_nvr_playback_dark", "desktop_chromium", full=True)

            set_env(390, 844, 3.0, True, "light")
            nav(app_url("nvr"), "[data-testid='nvr-workbench']"); set_theme("light")
            cdp.eval_js("document.querySelector('[data-testid=\"nvr-tab-playback\"]')?.click()")
            nvr_playback_light_ok = wait_u(
                "Boolean(document.querySelector('[data-testid=\"nvr-playback-view\"] .hg-nvr-dates-rail button[aria-pressed=\"true\"]'))",
                6.0,
            )
            snap("16a_mobile_chromium_nvr_playback_light", "mobile_chromium", full=True)
            nvr_playback_ok = bool(nvr_playback_dark_ok and nvr_playback_light_ok)
            cdp.eval_js("document.querySelector('[data-testid=\"nvr-tab-cameras\"]')?.click()")
            nvr_cameras_ok = wait_u("Boolean(document.querySelector('[data-testid=\"nvr-cameras-view\"]'))", 5.0)
            snap("16_mobile_chromium_nvr_cameras_light", "mobile_chromium", full=True)
            nvr_workbench_ok = bool(
                nvr_shadow_ok
                and nvr_cam_modal_open
                and nvr_cam_modal_closed
                and nvr_folder_open
                and nvr_folder_closed
                and nvr_time_inputs_ok
                and nvr_playback_ok
                and nvr_cameras_ok
            )

            nav(app_url("qbittorrent"), "[data-testid='download-managed-engine-panel']"); set_theme("light")
            wait_for_brand_logo()
            wait_u("document.querySelectorAll('[data-testid=\"download-managed-engine-panel\"] .hg-wb-actions button').length >= 2", 5.0)
            snap("14a_mobile_chromium_download_light", "mobile_chromium", full=True)
            mobile_download_wrap_ok = bool(cdp.eval_js("""(()=>{const panel=document.querySelector('[data-testid="download-managed-engine-panel"]');if(!panel)return false;const pr=panel.getBoundingClientRect();const btns=[...panel.querySelectorAll('.hg-wb-actions button')];const ov=Math.max(0, document.documentElement.scrollWidth - window.innerWidth);return btns.length>=2 && ov===0 && btns.every(b=>{const r=b.getBoundingClientRect();return r.right<=pr.right+1 && r.left>=pr.left-1;});})()"""))
            cdp.eval_js("window.__hgShowToast?.('操作已完成，测试底部通知避让确认按钮')")
            wait_u("Boolean(document.querySelector('[data-testid=\"hg-toast-banner\"]:not([hidden])'))", 5.0)
            cdp.eval_js("document.getElementById('download-open-new-task-btn')?.click()")
            wait_u("Boolean(document.querySelector('[data-testid=\"download-submit-task-btn\"]'))", 5.0)
            mobile_modal_toast_avoidance_ok = bool(cdp.eval_js("""(() => {
              const toast = document.querySelector('[data-testid="hg-toast-banner"]:not([hidden])');
              const btn = document.querySelector('[data-testid="download-submit-task-btn"]');
              if (!toast || !btn) return false;
              const tr = toast.getBoundingClientRect();
              const br = btn.getBoundingClientRect();
              if (tr.height <= 0 || br.height <= 0) return false;
              const noOverlap = tr.bottom <= br.top - 1 || tr.top >= br.bottom + 1;
              const hit = document.elementFromPoint(br.left + br.width / 2, br.top + br.height / 2);
              return Boolean(noOverlap && hit && (hit === btn || btn.contains(hit)));
            })()"""))
            esc()
            wait_u("Boolean(!document.querySelector('[data-testid=\"download-submit-task-btn\"]'))", 5.0)

            inner_failures = validate_expected_inner_checks(captures)
            for extra_err in (mx_logo_err, ali_logo_err):
                if extra_err is not None:
                    inner_failures.append(extra_err)
            plugin_brand_icons_ok = (
                mx_logo_err is None
                and ali_logo_err is None
                and not any(
                    "brandLogo" in err or any(err.startswith(f"{s}:") for s in PLUGIN_BRAND_SCREENS)
                    for err in inner_failures
                )
            )
            lan_auth_card_width_ok = not any(
                "lanAuthCard" in err
                or err.startswith("08_desktop_chromium_lan_login_light:")
                or err.startswith("08a_desktop_chromium_lan_reset_light:")
                for err in inner_failures
            )

            summary = {
                "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "chromeBinary": chrome_bin,
                "captureCount": len(captures),
                "iframeSingleTopbarVerified": single_topbar,
                "iframeWorkbenchReturnClosed": bool(return_closed),
                "nestedEscapeSingleLayerDismissal": nested_escape,
                "hubMoreMenuVerified": hub_more_menu_ok,
                "desktopMicroAppScrollVerified": desktop_micro_app_scroll_ok,
                "chartPopoverVerified": chart_popover_ok,
                "modalBlurAndZeroJitterVerified": modal_blur_and_jitter_ok,
                "folderBrowserHierarchyVerified": folder_hierarchy_ok,
                "downloadNatCheckboxVerified": download_nat_checkbox_ok,
                "pcbackupCompanionAndPairingVerified": pcbackup_companion_ok,
                "glassButtonsVerified": glass_buttons_ok,
                "springSliderVerified": spring_slider_ok,
                "officialMonitorVerified": official_monitor_ok,
                "semanticCapacityCopyVerified": bool(normal_storage_copy_ok and high_pressure_copy_ok),
                "noWaitingRateCopyVerified": no_waiting_rate_copy_ok,
                "dockerVolumesNetworksVerified": docker_volumes_networks_ok,
                "webdavEditConnVerified": webdav_edit_conn_ok,
                "webdavAutoCompletionVerified": webdav_auto_completion_ok,
                "webdavConfirmDeleteVerified": webdav_confirm_delete_ok,
                "downloadErrorStateVerified": download_error_state_ok,
                "nvrWorkbenchVerified": nvr_workbench_ok,
                "pluginBrandIconsVerified": plugin_brand_icons_ok,
                "lanAuthCardWidthVerified": lan_auth_card_width_ok,
                "sliderNoOverflowVerified": slider_no_overflow_ok,
                "pluginInfoStorageVerified": plugin_info_storage_ok,
                "pinnedIndicatorAndToastVerified": pinned_indicator_toast_ok,
                "mobileDockerImagesWrapVerified": mobile_docker_images_wrap_ok,
                "mobileDownloadWrapVerified": mobile_download_wrap_ok,
                "mobileModalToastAvoidanceVerified": mobile_modal_toast_avoidance_ok,
                "mobilePickerFullscreenVerified": mobile_picker_fullscreen_ok,
                "lazyDelayedEscCancelVerified": lazy_delayed_cancel_ok,
                "lazy404MarketUsableVerified": lazy_404_market_ok,
                "consoleErrors": cdp.console_errors,
                "pageErrors": cdp.page_errors,
                "innerCheckFailures": inner_failures,
                "captures": captures,
            }
            _capture_diagnostic_screenshot_if_needed(
                cdp,
                output_dir,
                summary,
                capture_screenshots=capture_screenshots,
            )
            (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            return summary
        except Exception:
            if cdp is not None:
                try:
                    cdp.screenshot(output_dir / "failure_crash.png", full_page=False)
                except Exception:
                    pass
            raise
        finally:
            if cdp is not None: cdp.close()
            proc.terminate()
            try: proc.wait(timeout=5)
            except subprocess.TimeoutExpired: proc.kill()
            for s in servers: s.shutdown(); s.server_close()
            nvr_media.close()
            nvr_engine.close()
            for rep in notif_reporters: rep.close(timeout=1.0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path(tempfile.gettempdir()) / "ui-smoke-screenshots")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--capture-screenshots", action="store_true")
    args = parser.parse_args()
    summary = run_walkthrough(args.output_dir, capture_screenshots=args.capture_screenshots)
    ov = sum(1 for c in summary["captures"] if c["audit"]["horizontalOverflowPx"] > 0)
    un = sum(len(c["audit"]["unlabeledControls"]) for c in summary["captures"])
    cl = sum(len(c["audit"]["clippedButtons"]) for c in summary["captures"])
    cw = sum(len(c["audit"]["contrastWarnings"]) for c in summary["captures"])
    in_fail = list(summary.get("innerCheckFailures") or [])
    print(json.dumps({
        "captureCount": summary["captureCount"],
        "iframeSingleTopbarVerified": summary["iframeSingleTopbarVerified"],
        "iframeWorkbenchReturnClosed": summary["iframeWorkbenchReturnClosed"],
        "nestedEscapeSingleLayerDismissal": summary["nestedEscapeSingleLayerDismissal"],
        "hubMoreMenuVerified": summary["hubMoreMenuVerified"],
        "desktopMicroAppScrollVerified": summary["desktopMicroAppScrollVerified"],
        "chartPopoverVerified": summary["chartPopoverVerified"],
        "modalBlurAndZeroJitterVerified": summary["modalBlurAndZeroJitterVerified"],
        "folderBrowserHierarchyVerified": summary["folderBrowserHierarchyVerified"],
        "downloadNatCheckboxVerified": summary["downloadNatCheckboxVerified"],
        "pcbackupCompanionAndPairingVerified": summary["pcbackupCompanionAndPairingVerified"],
        "glassButtonsVerified": summary["glassButtonsVerified"],
        "springSliderVerified": summary["springSliderVerified"],
        "officialMonitorVerified": summary["officialMonitorVerified"],
        "semanticCapacityCopyVerified": summary["semanticCapacityCopyVerified"],
        "noWaitingRateCopyVerified": summary["noWaitingRateCopyVerified"],
        "dockerVolumesNetworksVerified": summary["dockerVolumesNetworksVerified"],
        "webdavEditConnVerified": summary["webdavEditConnVerified"],
        "webdavAutoCompletionVerified": summary["webdavAutoCompletionVerified"],
        "webdavConfirmDeleteVerified": summary["webdavConfirmDeleteVerified"],
        "downloadErrorStateVerified": summary["downloadErrorStateVerified"],
        "nvrWorkbenchVerified": summary["nvrWorkbenchVerified"],
        "pluginBrandIconsVerified": summary["pluginBrandIconsVerified"],
        "lanAuthCardWidthVerified": summary["lanAuthCardWidthVerified"],
        "sliderNoOverflowVerified": summary["sliderNoOverflowVerified"],
        "pluginInfoStorageVerified": summary["pluginInfoStorageVerified"],
        "pinnedIndicatorAndToastVerified": summary["pinnedIndicatorAndToastVerified"],
        "mobileDockerImagesWrapVerified": summary["mobileDockerImagesWrapVerified"],
        "mobileDownloadWrapVerified": summary["mobileDownloadWrapVerified"],
        "mobileModalToastAvoidanceVerified": summary["mobileModalToastAvoidanceVerified"],
        "mobilePickerFullscreenVerified": summary["mobilePickerFullscreenVerified"],
        "lazyDelayedEscCancelVerified": summary["lazyDelayedEscCancelVerified"],
        "lazy404MarketUsableVerified": summary["lazy404MarketUsableVerified"],
        "consoleErrorCount": len(summary["consoleErrors"]),
        "pageErrorCount": len(summary["pageErrors"]),
        "overflowScreens": ov,
        "unlabeledControlInstances": un,
        "clippedButtonInstances": cl,
        "contrastWarningInstances": cw,
        "innerCheckFailureCount": len(in_fail),
        "innerCheckFailures": in_fail,
        "summaryFile": str(args.output_dir / "summary.json"),
    }, ensure_ascii=False, indent=2))
    if args.strict and _has_strict_failure(summary):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
