"""Offline mock backends, gateway proxy, and NVR media seeding for UI smoke walkthrough."""

from __future__ import annotations

import base64
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
import types
import urllib.parse
from typing import Any

from hub.installer import HubInstaller
from hub.notification_reporter import HubNotificationReporter
from hub.security import DataPoolSandbox
from hub.server import HubWebServer
from scripts.ui_smoke.loader import REPO_ROOT, load_plugin_backend_module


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
            raise load_plugin_backend_module("cloudsync").CloudProviderError("invalid_app_id", "此 App ID 不可用")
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
        super().__init__(("127.0.0.1", 0), AppGatewayHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def _seed_nvr_playback_fixture(nvr_engine: Any, library: Path) -> None:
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


@dataclass
class WalkthroughCluster:
    gw_port: int
    lan_port: int
    password: str
    dm_b: MockDeviceMonitorBackend
    finish_pull: threading.Event
    cache_attached: threading.Event
    finish_webdav_copy: threading.Event
    qb_driver: WalkthroughDownloadDriver
    active_task: dict[str, Any]
    gw_115: WalkthroughCloudGateway
    nvr_sandbox: DataPoolSandbox
    nvr_engine: Any


def start_walkthrough_cluster(root: Path, installer: HubInstaller, stack: ExitStack) -> WalkthroughCluster:
    """Start Hub (App + LAN) and all first-party plugin servers for the 4-env walkthrough."""
    dm_mod = load_plugin_backend_module("devicemanager")
    dockerctl_mod = load_plugin_backend_module("dockerctl")
    pcbackup_mod = load_plugin_backend_module("pcbackup")
    webdav_mod = load_plugin_backend_module("webdav")
    download_mod = load_plugin_backend_module("download")
    cloudsync_mod = load_plugin_backend_module("cloudsync")
    nvr_mod = load_plugin_backend_module("nvr")

    proxy_tok = "ui-smoke-proxy-secret"
    pool_mount = root / "pool"
    for d in ("Photos", "Photos/2026", "MediaLibrary", "WorkArchive", "Documents"):
        (pool_mount / "u10001" / "data" / d).mkdir(parents=True, exist_ok=True)

    kw_proxy = {
        "user_id": "u10001",
        "admin_users": {"u10001", "10001"},
        "dev": False,
        "trusted_proxy": True,
        "proxy_token": proxy_tok,
        "require_account_header": True,
    }
    hub_app = HubWebServer(
        ("127.0.0.1", 0),
        installer=installer,
        admin_users={"u10001", "10001"},
        trusted_proxy=True,
        proxy_token=proxy_tok,
        require_account_header=True,
        state_dir=root / "h_app",
        internal_notification_socket=("127.0.0.1", 0),
    )
    assert hub_app.internal_notification_server is not None
    notif_addr = hub_app.internal_notification_server.server_address
    assert isinstance(notif_addr, tuple)
    notif_reporters: list[HubNotificationReporter] = []
    hub_lan = HubWebServer(
        ("127.0.0.1", 0),
        installer=installer,
        admin_users={"u10001", "10001"},
        trusted_proxy=False,
        shared_security_from=hub_app,
    )
    password = "walkthrough-owner-password"
    hub_lan.lan_auth.reset_password(password)
    dm_b = MockDeviceMonitorBackend(root / "dm_st", dm_mod.UpsMonitorPairing(root / "dm_st"))
    dm_srv = dm_mod.DeviceManagerHTTPServer(
        ("127.0.0.1", 0), backend=dm_b, ui_dir=REPO_ROOT / "adapters" / "devicemanager" / "ui", **kw_proxy
    )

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
    dk_srv = dockerctl_mod.DockerCtlHTTPServer(
        ("127.0.0.1", 0),
        backend=dockerctl_mod.DockerCtlBackend(
            state_dir=root / "dk_s", compose_dir=root / "dk_c", pool_mount=pool_mount, owner_id="u10001",
            cmd_runner=fake_dk, http_long_op_wait_sec=0, notification_reporter=dk_notifier,
        ),
        ui_dir=REPO_ROOT / "adapters" / "dockerctl" / "ui",
        **kw_proxy,
    )
    pcb_b = pcbackup_mod.PcBackupBackend(state_dir=root / "pcb_s", pool_mount=pool_mount, owner_id="u10001")
    pairing_doc = pcb_b.create_pairing(nas_url="https://127.0.0.1:18443", cert_sha256="b" * 64, label="Smoke")
    pair_code = json.loads(base64.urlsafe_b64decode(pairing_doc["pairingBundle"].split(":", 1)[1] + "===").decode())["pairCode"]
    exch_doc = pcb_b.exchange_pairing(
        pair_code=pair_code,
        device_name="Studio-PC",
        authorized_sources=[{"sourceId": "src-studio", "displayName": "Workspace", "displayPath": r"D:\Workspace", "available": True, "revoked": False}],
    )
    pcb_b.create_job(device_id=exch_doc["deviceId"], source_id="src-studio", nas_target_path="/nas/pool0/u10001/data/WorkArchive", schedule="6h")
    pcb_srv = pcbackup_mod.PcBackupHTTPServer(
        ("127.0.0.1", 0), backend=pcb_b, ui_dir=REPO_ROOT / "adapters" / "pcbackup" / "ui", lan_tls_cert_sha256="b" * 64, **kw_proxy
    )
    finish_webdav_copy = threading.Event()

    def walkthrough_rclone(_binary, args, **_kwargs):
        if args[0] == "copy":
            return (0 if finish_webdav_copy.wait(timeout=15) else 1), "", ""
        return 0, json.dumps([{"Name": "Backup", "IsDir": True}]), ""

    wd_b = webdav_mod.WebdavBackend(state_dir=root / "wd_s", pool_mount=pool_mount, owner_id="u10001", rclone_runner=walkthrough_rclone)
    wd_c = wd_b.upsert_connection(name="家庭备份盘", url="http://192.168.31.200:5005/dav", username="admin", password="pw")
    wd_b.create_task(name="相册同步", direction="upload", connection_id=wd_c["id"], nas_path="/nas/pool0/u10001/data/Photos", remote_path="/Backup", schedule="6h")
    wd_srv = webdav_mod.WebdavHTTPServer(("127.0.0.1", 0), backend=wd_b, ui_dir=REPO_ROOT / "adapters" / "webdav" / "ui", **kw_proxy)
    qb_driver = WalkthroughDownloadDriver()
    qb_notifier = HubNotificationReporter("qbittorrent", "qBittorrent", tcp_address=notif_addr)
    notif_reporters.append(qb_notifier)
    qb_b = download_mod.DownloadBackend(provider_id="qbittorrent", state_dir=root / "qb_s", pool_mount=pool_mount, owner_id="u10001", driver=qb_driver, notification_reporter=qb_notifier)
    active_task = qb_b.create_task(source_uri="magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Ubuntu-24.04.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
    qb_b.create_task(source_uri="https://mirrors.example.org/missing-check/ArchLinux-2026.torrent", save_path="/nas/pool0/u10001/data/Documents")
    qb_srv = download_mod.DownloadHTTPServer(("127.0.0.1", 0), backend=qb_b, ui_dir=REPO_ROOT / "adapters" / "qbittorrent" / "ui", **kw_proxy)
    mx_notifier = HubNotificationReporter("motrix", "Motrix", tcp_address=notif_addr)
    notif_reporters.append(mx_notifier)
    mx_b = download_mod.DownloadBackend(provider_id="motrix", state_dir=root / "mx_s", pool_mount=pool_mount, owner_id="u10001", driver=WalkthroughDownloadDriver(), notification_reporter=mx_notifier)
    mx_srv = download_mod.DownloadHTTPServer(("127.0.0.1", 0), backend=mx_b, ui_dir=REPO_ROOT / "adapters" / "motrix" / "ui", **kw_proxy)
    gw_115 = WalkthroughCloudGateway("115sync")
    c115_srv = cloudsync_mod.CloudSyncHTTPServer(
        ("127.0.0.1", 0),
        backend=cloudsync_mod.CloudSyncBackend(provider_id="115sync", state_dir=root / "115_s", pool_mount=pool_mount, owner_id="u10001", gateway=gw_115),
        ui_dir=REPO_ROOT / "adapters" / "115sync" / "ui",
        **kw_proxy,
    )
    ali_srv = cloudsync_mod.CloudSyncHTTPServer(
        ("127.0.0.1", 0),
        backend=cloudsync_mod.CloudSyncBackend(provider_id="aliyundrivesync", state_dir=root / "ali_s", pool_mount=pool_mount, owner_id="u10001", gateway=WalkthroughCloudGateway("aliyundrivesync")),
        ui_dir=REPO_ROOT / "adapters" / "aliyundrivesync" / "ui",
        **kw_proxy,
    )
    nvr_sandbox = DataPoolSandbox(pool_mount, "u10001", require_ready=True)
    nvr_engine = nvr_mod.ManagedNvrEngine(root / "nvr_s", nvr_sandbox, root / "unused-nvr-bin")
    nvr_notifier = HubNotificationReporter("nvr", "摄像头录像", tcp_address=notif_addr)
    notif_reporters.append(nvr_notifier)
    nvr_media = nvr_mod.NvrMedia(nvr_engine, nvr_sandbox, notification_reporter=nvr_notifier)
    nvr_srv = nvr_mod.NvrHTTPServer(
        ("127.0.0.1", 0), engine=nvr_engine, media=nvr_media, install_state=installer.state_dir / "nvr.json",
        ui_dir=REPO_ROOT / "adapters" / "nvr" / "ui", **kw_proxy,
    )
    gw_srv = AppGatewayServer(
        hub_port=hub_app.server_port,
        plugin_ports={
            "devicemanager": dm_srv.server_port,
            "dockerctl": dk_srv.server_port,
            "pcbackup": pcb_srv.server_port,
            "webdav": wd_srv.server_port,
            "qbittorrent": qb_srv.server_port,
            "motrix": mx_srv.server_port,
            "115sync": c115_srv.server_port,
            "aliyundrivesync": ali_srv.server_port,
            "nvr": nvr_srv.server_port,
        },
        proxy_token=proxy_tok,
    )

    for rep in reversed(notif_reporters):
        stack.callback(rep.close, timeout=1.0)
    stack.callback(nvr_engine.close)
    stack.callback(nvr_media.close)

    servers = [hub_app, hub_lan, dm_srv, dk_srv, pcb_srv, wd_srv, qb_srv, mx_srv, c115_srv, ali_srv, nvr_srv, gw_srv]
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
        stack.callback(s.server_close)
        stack.callback(s.shutdown)

    return WalkthroughCluster(
        gw_port=gw_srv.server_port,
        lan_port=hub_lan.server_port,
        password=password,
        dm_b=dm_b,
        finish_pull=finish_pull,
        cache_attached=cache_attached,
        finish_webdav_copy=finish_webdav_copy,
        qb_driver=qb_driver,
        active_task=active_task,
        gw_115=gw_115,
        nvr_sandbox=nvr_sandbox,
        nvr_engine=nvr_engine,
    )
