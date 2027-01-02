"""Shared HTTP mock handlers, driver stubs, and backend helpers for downloader tests."""

from __future__ import annotations

import hashlib
import json
import sys
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from hub.notification_reporter import HubNotificationReporter
from tests._helpers import REPO_ROOT

for _adapter_rt in (
    REPO_ROOT / "adapters" / "qbittorrent" / "runtime",
    REPO_ROOT / "adapters" / "motrix" / "runtime",
):
    if str(_adapter_rt) not in sys.path:
        sys.path.insert(0, str(_adapter_rt))

import xmhub_motrix  # noqa: E402, F401
import xmhub_qbittorrent  # noqa: E402, F401
from shared.plugin_families.downloader import http_server as dl_http  # noqa: E402
from shared.plugin_families.downloader.backend import DownloadBackend  # noqa: E402
from shared.plugin_families.downloader.http_server import DownloadHTTPServer  # noqa: E402

_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def _bootstrap_http_tokens(port: int, provider_id: str) -> tuple[str, dict[str, str], dict[str, str]]:
    base = f"http://127.0.0.1:{port}/plugin/u10001/{provider_id}"
    hdr_name = "X-Qbittorrent-Session" if provider_id == "qbittorrent" else "X-Motrix-Session"
    idx_req = urllib.request.Request(
        f"{base}/index.html",
        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
    )
    with _NO_PROXY_OPEN(idx_req, timeout=5) as r_idx:
        html = r_idx.read().decode("utf-8")
    csrf = html.split('name="csrf" content="')[1].split('"')[0]
    sess = html.split('name="sess" content="')[1].split('"')[0]
    get_h = {hdr_name: sess}
    return base, get_h, {**get_h, "X-CSRF-Token": csrf}


def _http_req(url: str, hdrs: dict[str, str], payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers=({"Content-Type": "application/json", **hdrs} if payload is not None else hdrs),
        method="POST" if payload is not None else "GET",
    )
    try:
        with _NO_PROXY_OPEN(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


def _fake_container_command(argv, containers):
    """Model name reuse and immutable Docker IDs; never invoke a real Docker daemon."""
    op = argv[1]
    if op not in ("inspect", "run", "stop", "start", "rename", "rm"):
        return None
    for name, obj in containers.items():
        if "Id" not in obj:
            obj["Id"] = uuid.uuid4().hex
        obj["Name"] = "/" + name
    if op == "run":
        name = argv[argv.index("--name") + 1]
        if name in containers:
            return 1, "", "name already in use"
        labels = dict(argv[i+1].split("=", 1) for i, arg in enumerate(argv) if arg == "--label")
        mounts = dict(argv[i+1].split(":", 1) for i, arg in enumerate(argv) if arg == "--tmpfs")
        cid = uuid.uuid4().hex
        containers[name] = {"Id": cid, "Name": "/" + name, "State": {"Running": True, "Status": "running"},
                            "Config": {"Labels": labels, "Image": argv[-1]}, "HostConfig": {"Tmpfs": mounts}}
        return 0, cid + "\n", ""
    ref = argv[-1] if op == "rm" else argv[2]
    name = next((n for n, obj in containers.items() if ref in (n, obj["Id"])), None)
    if name is None:
        return 1, "", "No such object"
    if op == "inspect":
        return 0, json.dumps([containers[name]]), ""
    if op in ("stop", "start"):
        containers[name]["State"] = {"Running": op == "start", "Status": "running" if op == "start" else "exited"}
    elif op == "rm":
        del containers[name]
    elif op == "rename":
        if argv[3] in containers:
            return 1, "", "name already in use"
        containers[argv[3]] = containers.pop(name)
    return 0, "", ""


class StubDownloadDriver:
    def __init__(self) -> None:
        self.added: list[tuple[str, Path, str]] = []
        self.added_torrents: list[tuple[bytes, str, Path, str]] = []
        self.actions: list[tuple[str, str]] = []
        self.limits: list[tuple[int, int]] = []
        self.tasks_by_gid: dict[str, tuple[Path, str]] = {}
        self.completion_by_gid: dict[str, dict[str, Any]] = {}

    def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
        self.added.append((uri, host_save_dir, task_name))
        gid = f"gid-{len(self.added)}"
        self.tasks_by_gid[gid] = (host_save_dir, task_name)
        return gid

    def add_torrent(self, torrent_bytes: bytes, filename: str, host_save_dir: Path, task_name: str) -> str:
        self.added_torrents.append((torrent_bytes, filename, host_save_dir, task_name))
        gid = f"tgid-{len(self.added_torrents)}"
        self.tasks_by_gid[gid] = (host_save_dir, task_name)
        return gid

    def apply_action(self, engine_gid: str, action: str) -> None:
        self.actions.append((engine_gid, action))
        if action == "pause" and engine_gid in self.completion_by_gid:
            self.completion_by_gid[engine_gid]["status"] = "paused"

    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None:
        self.limits.append((download_mib, upload_mib))

    def query_task_completion(self, engine_gid: str) -> dict[str, Any]:
        if engine_gid in self.completion_by_gid:
            return self.completion_by_gid[engine_gid]
        save_dir, name = self.tasks_by_gid[engine_gid]
        return {"engineCompleted": True, "totalBytes": 12, "files": [{"path": str(save_dir / name), "size": 12}]}



def make_valid_torrent(name: str = "ubuntu-24.04.iso") -> bytes:
    """Build a minimal valid single-file bencoded .torrent payload."""
    ann = b"http://tracker.test/ann"
    name_b = name.encode("utf-8")
    info_dict = (
        b"d6:lengthi1024e4:name"
        + str(len(name_b)).encode("ascii")
        + b":"
        + name_b
        + b"12:piece lengthi16384e6:pieces20:"
        + (b"A" * 20)
        + b"e"
    )
    return b"d8:announce" + str(len(ann)).encode("ascii") + b":" + ann + b"4:info" + info_dict + b"e"


def make_mock_engines_handler(
    *,
    qb_state: dict[str, Any],
    qb_actions: list[tuple[str, str]],
    motrix_calls: list[tuple[str, str, list[Any]]],
    motrix_tasks: dict[str, dict[str, Any]],
    mx_mode: list[str],
    shard_count: int,
    big_save: Path,
    sel_save: Path,
    qb_big: list[dict[str, Any]],
    mx_big: list[dict[str, Any]],
) -> type[BaseHTTPRequestHandler]:
    """Build a combined mock HTTP handler for qBittorrent Web API v2 and Motrix RPC."""
    class MockEnginesHandler(BaseHTTPRequestHandler):
        def log_message(self, *_a: Any) -> None:
            return

        def _send(self, code: int, raw: bytes, ctype: str = "application/json", extra_hdrs: dict[str, str] | None = None) -> None:
            self.send_response(code)
            if ctype:
                self.send_header("Content-Type", ctype)
            for k, v in (extra_hdrs or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/api/v2/torrents/info":
                qb_state["polls"] += 1
                tag_q = (qs.get("tag") or [""])[0]
                h_q = (qs.get("hashes") or [""])[0]
                if tag_q and tag_q in qb_state["tag_to_hash"]:
                    rows = [{"hash": qb_state["tag_to_hash"][tag_q], "tags": tag_q}]
                elif h_q:
                    rows = []
                    for h_part in h_q.split("|"):
                        if h_part == "3200" * 10:
                            rows.append({"hash": h_part, "progress": 1.0, "amount_left": 0, "size": shard_count, "save_path": str(big_save), "state": "uploading"})
                        elif h_part == "beef" * 10:
                            rows.append({"hash": h_part, "progress": 1.0, "amount_left": 0, "size": 12, "total_size": 1012, "save_path": str(sel_save), "state": qb_state["selective_state"]})
                        elif h_part == "cccc" * 10:
                            rows.append({"hash": h_part, "name": "Delayed.iso", "tags": qb_state["tags"][-1] if qb_state["tags"] else "", "progress": 0.25, "size": 1000, "amount_left": 750, "state": "downloading"})
                        elif h_part == "bbbb" * 10:
                            rows.append({"hash": h_part, "name": "Fedora.torrent", "tags": qb_state["tags"][0] if qb_state["tags"] else "", "progress": 0.5, "size": 1000, "amount_left": 500, "state": "downloading"})
                    if not rows and "|" not in h_q:
                        rows = (
                            [{"hash": "aaaa" * 10, "name": "Foreign.iso", "tags": "ext"}]
                            if qb_state["polls"] == 1
                            else [{"hash": "aaaa" * 10, "name": "Foreign.iso", "tags": "ext"}, {"hash": "bbbb" * 10, "name": "Fedora.torrent", "tags": qb_state["tags"][0]}]
                        )
                elif len(qb_state["tags"]) >= 2 and tag_q == qb_state["tags"][1]:
                    rows = (
                        [{"hash": "cccc" * 10, "name": "Delayed.iso", "tags": tag_q, "progress": 0.25, "size": 1000, "amount_left": 750, "state": "downloading"}]
                        if qb_state["delayed"]
                        else [{"hash": "aaaa" * 10, "name": "Foreign.iso", "tags": "ext"}]
                    )
                elif qb_state["delayed"] and not h_q:
                    rows = [{"hash": "cccc" * 10, "name": "Delayed.iso", "tags": qb_state["tags"][-1], "progress": 0.25, "size": 1000, "amount_left": 750, "state": "downloading"}]
                else:
                    rows = (
                        [{"hash": "aaaa" * 10, "name": "Foreign.iso", "tags": "ext"}]
                        if qb_state["polls"] == 1
                        else [{"hash": "aaaa" * 10, "name": "Foreign.iso", "tags": "ext"}, {"hash": "bbbb" * 10, "name": "Fedora.torrent", "tags": qb_state["tags"][0]}]
                    )
                return self._send(200, json.dumps(rows).encode("utf-8"))
            if parsed.path == "/api/v2/torrents/files":
                h = (qs.get("hash") or [""])[0]
                if qb_state["corrupt"]:
                    return self._send(200, b'[{"name":"bad"')
                if h == "3200" * 10:
                    return self._send(200, json.dumps(qb_big).encode("utf-8"))
                if h == "beef" * 10:
                    return self._send(200, json.dumps([{"name": "selected.bin", "size": 12, "progress": 1.0, "priority": 1}, {"name": "unselected.bin", "size": 1000, "progress": 0.0, "priority": 0}]).encode("utf-8"))
                return self._send(200, json.dumps([{"name": "Delayed.iso", "size": 1000, "progress": 0.25}]).encode("utf-8"))
            self._send(404, b"")

        def do_POST(self) -> None:
            raw_p = self.path.split("?", 1)[0]
            raw_body = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
            if raw_p.startswith("/api/v2/"):
                if raw_p == "/api/v2/auth/login":
                    st, body = qb_state["login_responses"].pop(0) if qb_state["login_responses"] else (200, b"Ok.")
                    hdr = {"Set-Cookie": "SID=sid-ok; Path=/"} if (st == 204 or body == b"Ok.") else {}
                    return self._send(st, body, "text/plain", hdr)
                if raw_p == "/api/v2/torrents/add":
                    form = urllib.parse.parse_qs(raw_body.decode("utf-8"))
                    qb_state["tags"].append((form.get("tags") or [""])[0])
                    if qb_state["fail_add"] == "http400":
                        return self._send(400, b"", "text/plain")
                    if qb_state["fail_add"] == "conflict":
                        return self._send(409, b"", "text/plain")
                    if qb_state["fail_add"] == "fails":
                        return self._send(200, b"Fails.", "text/plain")
                    if qb_state["fail_add"] == "timeout":
                        time.sleep(0.45)
                        return
                    if "add_result" in qb_state:
                        status, result = qb_state["add_result"]
                        return self._send(status, json.dumps(result).encode("utf-8"))
                    return self._send(200, b"Ok.", "text/plain")
                if raw_p in ("/api/v2/torrents/stop", "/api/v2/torrents/start"):
                    form = urllib.parse.parse_qs(raw_body.decode("utf-8"))
                    qb_actions.append((raw_p.rsplit("/", 1)[1], form["hashes"][0]))
                return self._send(200, b"Ok.", "text/plain")
            if self.headers.get("Authorization") != "Bearer mx-op-tok":
                return self._send(401, json.dumps({"error": "unauthorized"}).encode("utf-8"))
            req_obj = json.loads(raw_body.decode("utf-8"))
            args = list(req_obj.get("args") or [])
            if raw_p.startswith("/rpc/command/"):
                ch = urllib.parse.unquote(raw_p.removeprefix("/rpc/command/"))
                motrix_calls.append(("command", ch, args))
                if mx_mode[0] == "http_500":
                    return self._send(500, b'{"error":"down"}')
                if ch == "command:createTask":
                    if mx_mode[0] == "invalid_source":
                        return self._send(200, b'{"outcome":"invalid-source","failure":{"code":"unsupportedScheme"}}')
                    sp = args[0]
                    tid = f"mtx-{len(motrix_tasks) + 1}"
                    fname = sp.get("filename") or sp.get("displayName") or "dl.bin"
                    motrix_tasks[tid] = {"id": tid, "engineTaskId": f"gid-{tid}", "name": fname, "finalName": fname, "saveDir": sp["saveDir"], "status": "downloading", "transitionPhase": "idle", "totalBytes": 14, "downloadedBytes": 0}
                    return self._send(200, json.dumps({"outcome": "created", "gid": f"gid-{tid}", "taskId": tid}).encode("utf-8"))
                if ch == "command:pauseTask" and args[0] in motrix_tasks:
                    motrix_tasks[args[0]]["status"] = "paused"
                if ch == "command:removeTask":
                    motrix_tasks.pop(str(args[0].get("taskId") or ""), None)
                if ch == "command:updateSettings":
                    return self._send(200, json.dumps({"saved": True}).encode("utf-8"))
                return self._send(200, json.dumps({"ok": True}).encode("utf-8"))
            if raw_p.startswith("/rpc/query/"):
                ch = urllib.parse.unquote(raw_p.removeprefix("/rpc/query/"))
                motrix_calls.append(("query", ch, args))
                if ch == "query:listTasks":
                    return self._send(200, json.dumps(list(motrix_tasks.values())).encode("utf-8"))
                tid = str(args[0])
                if mx_mode[0] == "big_mx":
                    return self._send(200, json.dumps({"protocol": "motrix-rpc-v1", "ok": True, "value": ({"status": "completed", "transitionPhase": "idle", "totalBytes": shard_count, "downloadedBytes": shard_count, "saveDir": str(big_save)} if ch == "query:getTaskDetail" else mx_big)}).encode("utf-8"))
                rec = motrix_tasks.get(tid)
                if ch == "query:getTaskDetail":
                    return self._send(200, json.dumps(rec).encode("utf-8"))
                return self._send(200, json.dumps([] if not rec else [{"index": 0, "path": rec["finalName"], "size": rec["totalBytes"], "selected": True, "completedBytes": rec["downloadedBytes"]}]).encode("utf-8"))
            self._send(404, b"")

    return MockEnginesHandler


class DownloadBackendTestCase(unittest.TestCase):
    """Base test case providing isolated DownloadBackend construction and cleanup."""

    def _make_backend(self, **kwargs: Any) -> DownloadBackend:
        provider_id = str(kwargs.get("provider_id") or "motrix")
        owner_label = "qBittorrent" if provider_id == "qbittorrent" else "Motrix"
        reporter = kwargs.get("notification_reporter")
        if reporter is None:
            reporter = HubNotificationReporter(provider_id, owner_label, enabled=False)
            kwargs["notification_reporter"] = reporter
        self.addCleanup(reporter.close, 2.0)
        backend = DownloadBackend(**kwargs)
        self.addCleanup(backend.close)
        return backend

    @staticmethod
    def _make_valid_torrent(name: str = "ubuntu-24.04.iso") -> bytes:
        return make_valid_torrent(name=name)
