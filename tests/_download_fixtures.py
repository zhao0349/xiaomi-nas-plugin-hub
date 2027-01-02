"""Shared offline fixtures and mock RPC servers for download backend tests."""

from __future__ import annotations

import hashlib
import json
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

import hub.services.download_service as dl_mod
from hub.notification_reporter import HubNotificationReporter
from hub.services.download_service import DownloadBackend
from tests._helpers import MockHTTPRequest, MockHTTPServer

NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def bootstrap_http_tokens(port: int, provider_id: str) -> tuple[str, dict[str, str], dict[str, str]]:
    base = f"http://127.0.0.1:{port}/plugin/u10001/{provider_id}"
    hdr_name = "X-Qbittorrent-Session" if provider_id == "qbittorrent" else "X-Motrix-Session"
    idx_req = urllib.request.Request(
        f"{base}/index.html",
        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
    )
    with NO_PROXY_OPEN(idx_req, timeout=5) as r_idx:
        html = r_idx.read().decode("utf-8")
    csrf = html.split('name="csrf" content="')[1].split('"')[0]
    sess = html.split('name="sess" content="')[1].split('"')[0]
    get_h = {hdr_name: sess}
    return base, get_h, {**get_h, "X-CSRF-Token": csrf}


def http_req(url: str, hdrs: dict[str, str], payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers=({"Content-Type": "application/json", **hdrs} if payload is not None else hdrs),
        method="POST" if payload is not None else "GET",
    )
    try:
        with NO_PROXY_OPEN(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


def fake_container_command(argv: list[str], containers: dict[str, dict[str, Any]]):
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
        labels = dict(argv[i + 1].split("=", 1) for i, arg in enumerate(argv) if arg == "--label")
        mounts = dict(argv[i + 1].split(":", 1) for i, arg in enumerate(argv) if arg == "--tmpfs")
        cid = uuid.uuid4().hex
        containers[name] = {
            "Id": cid,
            "Name": "/" + name,
            "State": {"Running": True, "Status": "running"},
            "Config": {"Labels": labels, "Image": argv[-1]},
            "HostConfig": {"Tmpfs": mounts},
        }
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


class MotrixRpcMock:
    """Reusable Motrix HTTP RPC mock backed by tests._helpers.MockHTTPServer."""

    def __init__(
        self,
        *,
        auth_token: str | None = "mx-op-tok",
        id_prefix: str = "mtx",
        strict_remove: bool = False,
        on_create: Callable[[str, dict[str, Any], str, str, int], dict[str, Any]] | None = None,
    ) -> None:
        self.auth_token = auth_token
        self.id_prefix = id_prefix
        self.strict_remove = strict_remove
        self._on_create = on_create
        self.tasks: dict[str, dict[str, Any]] = {}
        self.files: dict[str, list[dict[str, Any]]] = {}
        self.rpc_actions: list[tuple[str, Any]] = []
        self.remove_calls: list[str] = []
        self._seq = 0
        self.server = MockHTTPServer(
            {
                ("POST", "/rpc/command/*"): self._handle,
                ("POST", "/rpc/query/*"): self._handle,
            }
        )

    def _handle(self, req: MockHTTPRequest) -> Any:
        if self.auth_token is not None and req.headers.get("Authorization") != f"Bearer {self.auth_token}":
            return (401, {"error": "unauthorized"})
        args = list(req.json().get("args") or [])
        if req.path.startswith("/rpc/command/"):
            ch = urllib.parse.unquote(req.path.removeprefix("/rpc/command/"))
            self.rpc_actions.append((ch, args[0] if args else None))
            if ch == "command:createTask":
                self._seq += 1
                sp = args[0]
                tid = f"{self.id_prefix}-{self._seq}"
                payload = sp.get("payload") if isinstance(sp.get("payload"), dict) else {}
                uri = str(payload.get("uri") or (sp.get("uris") or [""])[0])
                btih = dl_mod._extract_btih_hex(uri) or ""
                if self._on_create is not None:
                    self.tasks[tid] = self._on_create(tid, sp, uri, btih, self._seq)
                else:
                    self.tasks[tid] = {
                        "id": tid,
                        "type": "magnet" if btih else "direct",
                        "kind": "bt" if btih else "direct",
                        "infoHash": btih,
                        "saveDir": sp["saveDir"],
                        "status": "downloading",
                        "transitionPhase": "following" if btih else "idle",
                        "totalBytes": 0 if btih else 1024,
                        "downloadedBytes": 0,
                        "downloadSpeed": 0,
                    }
                return {"outcome": "created", "gid": tid, "taskId": tid}
            if ch == "command:pauseTask" and args and args[0] in self.tasks:
                self.tasks[args[0]]["status"] = "paused"
            if ch == "command:removeTask":
                tid = str((args[0] or {}).get("taskId") or "") if args else ""
                self.remove_calls.append(tid)
                if self.strict_remove and tid not in self.tasks:
                    return (404, {"error": "task not found"})
                self.tasks.pop(tid, None)
            return {"ok": True}
        ch = urllib.parse.unquote(req.path.removeprefix("/rpc/query/"))
        if ch == "query:listTasks":
            return list(self.tasks.values())
        tid = str(args[0]) if args else ""
        if ch == "query:getTaskDetail":
            return self.tasks.get(tid)
        if ch == "query:getTaskFiles":
            return self.files.get(tid, [])
        return (404, b"")

    @property
    def url(self) -> str:
        return self.server.url

    def start(self) -> MotrixRpcMock:
        self.server.start()
        return self

    def stop(self) -> None:
        self.server.stop()


class DownloadTestCase(unittest.TestCase):
    """Base TestCase providing isolated DownloadBackend construction and cleanup."""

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
