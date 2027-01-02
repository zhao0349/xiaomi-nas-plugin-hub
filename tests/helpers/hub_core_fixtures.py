"""Shared fixtures and harnesses for Hub core test suites."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, contextmanager
import copy
from dataclasses import dataclass
import http.client
import http.cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.request
from unittest.mock import patch

from hub import deploy as deploy_mod
from hub.installer import HubInstaller
from hub.native_entry import plugin_socket_path
from hub.security import ZeroTrustPluginRequestHandler
from hub.server import HubWebServer
from hub.services.cloudsync_service import CloudProviderError
from tests._helpers import build_sample_catalog, json_request, start_test_server

STANDALONE_WORKBENCH_PLUGIN_IDS = (
    "songloft",
    "nvr",
    "dockerctl",
    "pcbackup",
    "webdav",
    "qbittorrent",
    "motrix",
    "115sync",
    "aliyundrivesync",
    "micloudbackup",
)


def write_managed_state(
    root: Path,
    *,
    plugin_id: str,
    name: str,
    version: str,
    plugin_num_id: int,
    port: int,
    service: str,
    nginx: str,
    entry_unix_http: bool = False,
    first_party_bridge: bool = False,
    native_projected: bool = False,
    source_id: str = "official",
    source_name: str = "内置第一方源",
    signer_fp: str | None = None,
) -> None:
    """Write a synthetic managed plugin state JSON under root/data/plugin/plugin-hub/state."""
    state_dir = root / "data/plugin/plugin-hub/state"
    state_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": name,
        "version": version,
        "pluginId": plugin_num_id,
        "port": port,
        "paths": {
            "releaseRoot": f"/data/plugin/{plugin_id}",
            "uiKey": plugin_id,
            "iconName": f"{plugin_id}.icon",
        },
        "service": service,
        "nginx": nginx,
        "healthPath": "/healthz",
        "registry": {"info": {}},
    }
    if first_party_bridge:
        manifest["firstPartySocketBridge"] = True
    if entry_unix_http:
        manifest["entry"] = {"type": "unix-http"}
        manifest["extension"] = {
            "author": "Community",
            "source": "https://example.invalid/plugin",
            "license": "GPL-3.0-only",
            "minHubVersion": "1.3.2",
            "architecture": "linux-arm64",
        }
    payload = {
        "managed": True,
        "userId": "u10001",
        "installedAt": 1765000000,
        "sourceId": source_id,
        "sourceName": source_name,
        "signerFingerprint": signer_fp,
        "nativeProjected": native_projected,
        "manifest": manifest,
    }
    (state_dir / f"{plugin_id}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def journal_line(message: str, timestamp: float | None = None, priority: str = "6") -> bytes:
    """Encode a synthetic journalctl JSON line with microsecond realtime timestamp."""
    return (
        json.dumps(
            {
                "MESSAGE": message,
                "PRIORITY": priority,
                "__REALTIME_TIMESTAMP": str(int((timestamp or time.time()) * 1000000)),
            },
            ensure_ascii=False,
        ).encode()
        + b"\n"
    )


def base_extension_manifest(plugin_id: str = "thirdpartyapp", plugin_num: int = 20001) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": "Third Party App",
        "version": "1.0.0",
        "pluginId": plugin_num,
        "port": 19001,
        "paths": {
            "releaseRoot": f"/data/plugin/{plugin_id}",
            "uiKey": plugin_id,
            "iconName": f"{plugin_id}.icon",
        },
        "service": f"xmhub-{plugin_id}.service",
        "nginx": f"xmhub-{plugin_id}.conf",
        "healthPath": "/healthz",
        "entry": {"type": "unix-http"},
        "extension": {
            "author": "Community Author",
            "source": "https://example.com/thirdpartyapp",
            "license": "MIT",
            "minHubVersion": "1.6.0",
            "architecture": "any",
        },
        "registry": {"frontend": {"desc": "Third party extension"}, "info": {}},
    }


def base_first_party_manifest(plugin_id: str = "newfirstparty", plugin_num: int = 12001) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": "New First Party",
        "version": "1.0.0",
        "pluginId": plugin_num,
        "port": 18201,
        "paths": {
            "releaseRoot": f"/data/plugin/{plugin_id}",
            "uiKey": plugin_id,
            "iconName": f"{plugin_id}.icon",
        },
        "service": f"xiaomi-{plugin_id}.service",
        "nginx": f"xiaomi-{plugin_id}.conf",
        "healthPath": "/healthz",
        "firstPartySocketBridge": True,
        "registry": {"frontend": {"desc": "Declarative first party"}, "info": {}},
    }


def spec_to_manifest(spec: dict[str, Any]) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "schemaVersion": 1,
        "id": spec["id"],
        "name": spec["name"],
        "version": spec["version"],
        "pluginId": spec["pluginId"],
        "port": spec["port"],
        "paths": {
            "releaseRoot": spec["releaseRoot"],
            "uiKey": spec["uiKey"],
            "iconName": spec["iconName"],
        },
        "service": spec["service"],
        "nginx": spec["nginx"],
        "healthPath": spec["healthPath"],
        "registry": spec["registry"],
    }
    for key in (
        "firstPartySocketBridge",
        "category",
        "summary",
        "entry",
        "extension",
        "dataVersion",
        "minDataVersion",
        "bridge",
        "lanRouting",
        "lifecycle",
        "diagnostics",
        "logging",
    ):
        if key in spec:
            manifest[key] = copy.deepcopy(spec[key])
    return manifest


def raw_http_get(port: int, path: str, header_lines: list[tuple[str, str]]) -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest("GET", path)
        for key, value in header_lines:
            conn.putheader(key, value)
        conn.endheaders()
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


class SlowGateHandler(ZeroTrustPluginRequestHandler):
    gate_entered = threading.Event()
    release_gate = threading.Event()
    active_count = 0
    count_lock = threading.Lock()

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path == "/api/ping":
            if self._require_auth() is not None:
                self._send_json(200, {"ok": True})
            return
        if sub_path == "/api/hold":
            with SlowGateHandler.count_lock:
                SlowGateHandler.active_count += 1
                if SlowGateHandler.active_count >= 2:
                    SlowGateHandler.gate_entered.set()
            SlowGateHandler.release_gate.wait(timeout=5.0)
            self._send_json(200, {"ok": True})
            return
        super().handle_api_get(base_prefix, sub_path, query)


class LoopbackCloudGateway:
    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, str | int]:
        if not app_id or "invalid" in app_id:
            raise CloudProviderError("invalid_app_id", "invalid app id")
        return {
            "qrCodeToken": f"{provider_id}-tok-1",
            "qrUrl": f"https://example.invalid/qr/{provider_id}",
            "expiresInSec": 300,
        }

    def poll_device_auth(self, provider_id: str, app_id: str, qr_code_token: str) -> dict[str, str]:
        return {"status": "pending"}

    def probe_account_health(self, provider_id: str, app_id: str, access_token: str) -> dict[str, bool]:
        return {"ok": True}


@contextmanager
def installed_service(installer: HubInstaller, work: Path, pid: str):
    state = json.loads((installer.state_dir / f"{pid}.json").read_text(encoding="utf-8"))
    manifest = state["manifest"]
    release = installer.root / manifest["paths"]["releaseRoot"].lstrip("/")
    unit = (installer.root / "etc/systemd/system" / manifest["service"]).read_text(encoding="utf-8")
    cmd = shlex.split(re.search(r"^ExecStart=(.+)$", unit, re.M)[1])  # type: ignore[index]
    cmd = [arg.replace(manifest["paths"]["releaseRoot"], str(release)) for arg in cmd]
    sock = str(work / pid / "http.sock")
    cmd[cmd.index("--unix-socket") + 1] = sock
    cmd[cmd.index("--socket-group") + 1] = str(os.getgid())
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        probe_port = reservation.getsockname()[1]
    if "--port" in cmd:
        cmd[cmd.index("--port") + 1] = str(probe_port)
    else:
        cmd.extend(["--port", str(probe_port)])
    cmd.extend(["--state-dir", str(work / pid / "state"), "--pool-mount", str(work / "pool")])
    if pid == "dockerctl":
        cmd.extend(["--compose-dir", str(work / pid / "compose")])
    env = os.environ.copy()
    for key, value in re.findall(r"^Environment=(\w+)=(.+)$", unit, re.M):
        env[key] = value.replace(manifest["paths"]["releaseRoot"], str(release))
    with subprocess.Popen(
        [sys.executable, "-I", *cmd[1:]],
        env=env,
        cwd=work,
        stderr=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if child.poll() is not None:
                    raise AssertionError(child.stderr.read() if child.stderr else "exited")
                try:
                    if raw_http_get(probe_port, "/healthz", []) == 200:
                        break
                except OSError:
                    time.sleep(0.05)
            orig_sock_path = plugin_socket_path

            def _patched_sock_path(app_id: str, app_manifest=None) -> str:
                return sock if app_id == pid else orig_sock_path(app_id, app_manifest)

            with (
                patch("hub.native_entry.plugin_socket_path", side_effect=_patched_sock_path),
                patch("hub.server.plugin_socket_path", side_effect=_patched_sock_path),
            ):
                yield
        finally:
            child.terminate()
            child.wait(timeout=10)


@dataclass
class AuthenticatedHubHarness:
    installer: HubInstaller
    server: HubWebServer
    base_url: str
    opener: urllib.request.OpenerDirector
    auth: dict[str, Any]
    headers: dict[str, str]


@contextmanager
def start_authenticated_hub_server(
    installer: HubInstaller,
    *,
    password: str = "hub-test-password-123",
    user_id: str = "u10001",
    trusted_proxy: bool = False,
    **server_kwargs: Any,
):
    """Start a HubWebServer with a configured LAN password and an authenticated session."""
    server = HubWebServer(("127.0.0.1", 0), installer=installer, trusted_proxy=trusted_proxy, **server_kwargs)
    server.lan_auth.reset_password(password)
    start_test_server(server)
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        status, auth, _ = json_request(
            opener.open,
            f"{base_url}/api/auth/login",
            {"userId": user_id, "password": password},
        )
        if status != 200:
            raise AssertionError(f"Expected 200 from /api/auth/login, got {status}: {auth}")
        headers = {"X-Hub-Session": auth["sessionToken"], "X-CSRF-Token": auth["csrfToken"]}
        yield AuthenticatedHubHarness(
            installer=installer,
            server=server,
            base_url=base_url,
            opener=opener,
            auth=auth,
            headers=headers,
        )
    finally:
        server.shutdown()
        server.server_close()


class LocalReleaseServer:
    """Local HTTP server serving static release/catalog payloads with optional download stalling."""

    def __init__(self, urls: dict[str, bytes], *, release_url: str | None = None) -> None:
        self.urls = urls
        self.release_url = release_url
        self.stall = False
        self.resume = threading.Event()
        self.downloads = 0
        self._server: ThreadingHTTPServer | None = None
        self._patch: Any = None

    def start(self) -> LocalReleaseServer:
        fixture = self

        class _ReleaseHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                key = self.path[1:]
                if key not in fixture.urls:
                    self.send_error(404)
                    return
                payload = fixture.urls[key]
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if fixture.release_url and key == fixture.release_url:
                    fixture.downloads += 1
                    if fixture.stall:
                        self.wfile.write(payload[:1000])
                        self.wfile.flush()
                        fixture.resume.wait(8)
                        return
                self.wfile.write(payload)

            def log_message(self, *_args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _ReleaseHandler)
        start_test_server(self._server)
        port = self._server.server_port
        self._patch = patch(
            "hub.distribution._open_url",
            side_effect=lambda url: urllib.request.urlopen(f"http://127.0.0.1:{port}/{url}", timeout=5),
        )
        self._patch.start()
        return self

    def stop(self) -> None:
        self.resume.set()
        if self._patch is not None:
            self._patch.stop()
            self._patch = None
        if self._server is not None:
            try:
                self._server.shutdown()
            finally:
                self._server.server_close()
                self._server = None

    def __enter__(self) -> LocalReleaseServer:
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()


def prepare_deployed_nas_fixture(
    root: Path,
    work_dir: Path,
    *,
    plugin_id: str = "dockerctl",
    password: str = "test-password-for-diag-api",
) -> HubInstaller:
    """Deploy Hub into root, install a sample plugin, and create the data pool dir."""
    cat_dir, _pub, fp = build_sample_catalog(work_dir, plugin_id=plugin_id)
    root.mkdir(parents=True, exist_ok=True)
    deploy_mod.deploy_install(
        user_id="u10001",
        catalog_dir=cat_dir,
        root=root,
        public_key_sha256=fp,
        initial_password_reader=lambda: password,
    )
    hub_base = root / "data/plugin/plugin-hub"
    anchor = hub_base / "trusted-repository-public.pem"
    installer = HubInstaller(
        catalog_dir=cat_dir,
        public_key=anchor,
        user_id="u10001",
        root=root,
        execute_system=False,
    )
    installer.install(plugin_id)
    (root / "nas/pool0/u10001/data").mkdir(parents=True, exist_ok=True)
    return HubInstaller(
        catalog_dir=hub_base / "catalog",
        public_key=anchor,
        user_id="u10001",
        root=root,
        execute_system=False,
    )


def start_managed_plugin_server(
    stack: ExitStack,
    *,
    make_backend: Callable[[Any], Any],
    make_server: Callable[[Any], Any],
    make_reporter: Callable[[], Any] | None = None,
    starter: Callable[[Any], Any] = start_test_server,
) -> Any:
    """Start a plugin HTTP server with LIFO ExitStack cleanup for reporter, backend, and server."""
    reporter = None
    if make_reporter is not None:
        reporter = make_reporter()
        stack.callback(reporter.close, timeout=2.0)
    backend = make_backend(reporter)
    close_fn = getattr(backend, "close", None)
    if callable(close_fn):
        stack.callback(close_fn)
    server = make_server(backend)
    stack.callback(server.server_close)
    starter(server)
    stack.callback(server.shutdown)
    return server


def seed_docker_clean_fixtures(root_dir: Path) -> None:
    """Seed dockerctl state, compose, and bin files for clean-mode and data-version tests."""
    for rel, txt in (
        ("data/backup/plugins/dockerctl/state/ui.json", '{"theme":"dark"}'),
        ("data/backup/plugins/dockerctl/compose/app/c.yaml", "services: {}\n"),
        ("data/plugin/dockerctl/bin/docker-compose", "#!/bin/sh\n"),
    ):
        path = root_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(txt, encoding="utf-8")
