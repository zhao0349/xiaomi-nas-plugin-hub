"""Shared offline test fixtures and helpers for Xiaomi NAS Plugin Hub tests."""

from __future__ import annotations

import atexit
import contextlib
from dataclasses import dataclass
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from socketserver import BaseServer
from urllib.request import HTTPHandler, Request

from hub.manifest import validate_manifest
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached

REPO_ROOT = Path(__file__).resolve().parents[1]


def start_test_server(server: BaseServer) -> None:
    # shutdown() waits for the serve_forever poll, which defaults to half a second.
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()


@dataclass
class MockHTTPRequest:
    """Incoming HTTP request passed to MockHTTPServer route handlers."""

    method: str
    path: str
    raw_path: str
    query: dict[str, list[str]]
    headers: Any
    body: bytes
    handler: BaseHTTPRequestHandler

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")

    def json(self) -> Any:
        return json.loads(self.text or "{}")

    def form(self) -> dict[str, list[str]]:
        return urllib.parse.parse_qs(self.text)

    def query_first(self, key: str, default: str = "") -> str:
        return (self.query.get(key) or [default])[0]


@dataclass
class MockHTTPResponse:
    """HTTP response returned by a MockHTTPServer route."""

    status: int = 200
    body: Any = b""
    headers: dict[str, str] | None = None
    content_type: str | None = None


def _normalize_route_key(key: str | tuple[str, str]) -> tuple[str, str]:
    if isinstance(key, tuple):
        return key[0].upper(), key[1]
    return "*", key


class MockHTTPServer:
    """Reusable table-driven offline HTTP mock server and router.

    Supports exact `(method, path)` / `path` routes, prefix routes ending with `*`
    (e.g. `("POST", "/rpc/command/*")`), a `fallback` handler, JSON/raw-bytes/header
    responses, query parsing, and thread-safe request call recording.
    """

    def __init__(
        self,
        routes: dict[str | tuple[str, str], Any] | None = None,
        *,
        fallback: Callable[[MockHTTPRequest], Any] | None = None,
        default_not_found: Any = None,
    ) -> None:
        self._exact: dict[tuple[str, str], Any] = {}
        self._prefixes: list[tuple[str, str, Any]] = []
        for raw_key, target in (routes or {}).items():
            method, pattern = _normalize_route_key(raw_key)
            if pattern.endswith("*"):
                self._prefixes.append((method, pattern[:-1], target))
            else:
                self._exact[(method, pattern)] = target
        self._fallback = fallback
        self._default_not_found = (
            default_not_found if default_not_found is not None else MockHTTPResponse(404, b"")
        )
        self._calls_lock = threading.Lock()
        self.calls: list[MockHTTPRequest] = []
        self._started = False
        self._stopped = False

        router = self

        class _Handler(BaseHTTPRequestHandler):
            disable_nagle_algorithm = True

            def log_message(self, *_args: Any) -> None:
                return

            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                parsed = urllib.parse.urlsplit(self.path)
                req = MockHTTPRequest(
                    method=method,
                    path=parsed.path,
                    raw_path=self.path,
                    query=urllib.parse.parse_qs(parsed.query),
                    headers=self.headers,
                    body=raw_body,
                    handler=self,
                )
                with router._calls_lock:
                    router.calls.append(req)
                result = router._resolve(req)
                if result is None:
                    return
                self._write_response(result)

            def _write_response(self, result: Any) -> None:
                if isinstance(result, MockHTTPResponse):
                    status, body, extra_hdrs, ctype = (
                        result.status,
                        result.body,
                        result.headers,
                        result.content_type,
                    )
                elif isinstance(result, tuple):
                    if len(result) == 2:
                        status, body = result
                        extra_hdrs, ctype = None, None
                    elif len(result) == 3:
                        status, body, extra_hdrs = result
                        ctype = None
                    else:
                        status, body, ctype, extra_hdrs = result
                elif isinstance(result, (bytes, bytearray)):
                    status, body, extra_hdrs, ctype = 200, bytes(result), None, "application/octet-stream"
                elif isinstance(result, str):
                    status, body, extra_hdrs, ctype = 200, result, None, "text/plain"
                else:
                    status, body, extra_hdrs, ctype = 200, result, None, "application/json"

                if isinstance(body, (bytes, bytearray)):
                    raw = bytes(body)
                    resolved_ctype = ctype if ctype is not None else "application/octet-stream"
                elif isinstance(body, str):
                    raw = body.encode("utf-8")
                    resolved_ctype = ctype if ctype is not None else "text/plain; charset=utf-8"
                else:
                    raw = json.dumps(body).encode("utf-8")
                    resolved_ctype = ctype if ctype is not None else "application/json"

                self.send_response(status)
                hdr_dict = dict(extra_hdrs or {})
                has_ctype = any(k.lower() == "content-type" for k in hdr_dict)
                if resolved_ctype and not has_ctype:
                    self.send_header("Content-Type", resolved_ctype)
                for k, v in hdr_dict.items():
                    self.send_header(k, v)
                if not any(k.lower() == "content-length" for k in hdr_dict):
                    self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def do_GET(self) -> None:
                self._dispatch("GET")

            def do_POST(self) -> None:
                self._dispatch("POST")

            def do_PUT(self) -> None:
                self._dispatch("PUT")

            def do_DELETE(self) -> None:
                self._dispatch("DELETE")

            def do_PATCH(self) -> None:
                self._dispatch("PATCH")

            def do_HEAD(self) -> None:
                self._dispatch("HEAD")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)

    def _resolve(self, req: MockHTTPRequest) -> Any:
        target = self._exact.get((req.method, req.path))
        if target is None:
            target = self._exact.get(("*", req.path))
        if target is None:
            for method, prefix, candidate in self._prefixes:
                if (method == "*" or method == req.method) and req.path.startswith(prefix):
                    target = candidate
                    break
        if target is None:
            target = self._fallback if self._fallback is not None else self._default_not_found
        return target(req) if callable(target) else target

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> MockHTTPServer:
        try:
            start_test_server(self.server)
        except BaseException:
            self._stopped = True
            self.server.server_close()
            raise
        self._started = True
        return self

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        try:
            if self._started:
                self.server.shutdown()
        finally:
            self.server.server_close()

    def __enter__(self) -> MockHTTPServer:
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()


def _mark_tree_files_read_only(root: Path) -> None:
    """Prevent accidental in-place writes to process-cached catalog fixtures on POSIX."""
    if os.name != "posix":
        return
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            path.chmod(path.stat().st_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def _ensure_tree_files_writable(root: Path) -> None:
    """Restore owner write permission on copied catalog files so tests can tamper safely."""
    if os.name != "posix":
        return
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            path.chmod(path.stat().st_mode | stat.S_IWUSR)


@cache
def full_catalog_fixture() -> tuple[Path, Path, Path]:
    """Build the read-only offline catalog once per test process. Copy it before tampering."""
    from scripts.build_catalog import build_catalog

    temp = tempfile.TemporaryDirectory()
    atexit.register(temp.cleanup)
    base = Path(temp.name)
    catalog = base / "catalog"
    signing_key = base / "keys" / "signing.pem"
    build_catalog(catalog, signing_key, create_key=True, allow_missing_rclone=True,
                  allow_missing_mibee_nvr=True, allow_missing_songloft=True)
    _mark_tree_files_read_only(catalog)
    return catalog, catalog / "repository-public.pem", signing_key


@cache
def full_declarative_catalog_fixture(release_tag: str | None = "plugins-v2") -> tuple[Path, Path, Path]:
    """Build the read-only offline declarative catalog once per test process, sharing full_catalog_fixture()'s key."""
    from hub.manifest import MANIFEST_FORMAT_DECLARATIVE
    from scripts.build_catalog import build_catalog

    _, _, signing_key = full_catalog_fixture()
    temp = tempfile.TemporaryDirectory()
    atexit.register(temp.cleanup)
    base = Path(temp.name)
    catalog = base / "catalog-declarative"
    build_catalog(
        catalog,
        signing_key,
        create_key=False,
        release_tag=release_tag,
        allow_missing_rclone=True,
        allow_missing_mibee_nvr=True,
        allow_missing_songloft=True,
        manifest_format=MANIFEST_FORMAT_DECLARATIVE,
    )
    _mark_tree_files_read_only(catalog)
    return catalog, catalog / "repository-public.pem", signing_key


def copy_catalog_fixture(src: Path, dest: Path) -> Path:
    """Copy a cached read-only catalog directory into an isolated writable directory before tampering."""
    shutil.copytree(src, dest)
    _ensure_tree_files_writable(dest)
    return dest


@contextlib.contextmanager
def isolated_catalog_copy(src: Path) -> Iterator[Path]:
    """Yield a writable copy of a cached catalog directory inside a temporary directory."""
    with tempfile.TemporaryDirectory() as tmp:
        yield copy_catalog_fixture(src, Path(tmp) / "catalog")


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection subclass connecting to an AF_UNIX socket."""

    def __init__(self, sock_path: Path, host: str = "localhost", timeout: float = 5.0) -> None:
        super().__init__(host, timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        af_unix = getattr(socket, "AF_UNIX")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(str(self._sock_path))
        self.sock = sock


class UnixHTTPHandler(HTTPHandler):
    """urllib handler routing HTTP requests over an AF_UNIX socket."""

    def __init__(self, sock_path: Path) -> None:
        super().__init__()
        self._sock_path = sock_path

    def http_open(self, req: Request):
        return self.do_open(
            lambda host, timeout=5.0, **kwargs: UnixHTTPConnection(
                self._sock_path, host=host, timeout=timeout
            ),
            req,
        )


class FakeClock:
    """Deterministic monotonic + wall-clock test helper."""

    def __init__(self, boottime: float = 100.0, walltime: float = 1700000000.0) -> None:
        self.boottime = boottime
        self.walltime = walltime

    def advance(self, sec: float) -> None:
        self.boottime += sec
        self.walltime += sec

    def __call__(self) -> float:
        return self.boottime

    def wall(self) -> float:
        return self.walltime


def json_request(
    open_fn: Any,
    url: str,
    payload: Any = None,
    *,
    headers: dict[str, str] | None = None,
    method: str | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any], Any]:
    """Send a JSON HTTP request via urllib opener/urlopen and decode status, body, and headers."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_hdrs = dict(headers or {})
    if data is not None:
        req_hdrs.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=req_hdrs, method=method or ("POST" if data is not None else "GET"))
    try:
        with open_fn(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        code = exc.code
        hdrs = dict(exc.headers)
        exc.close()
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"raw": raw}
        return code, body, hdrs


def build_sample_catalog(
    work_dir: Path,
    plugin_id: str = "demoapp",
    version: str = "0.1.0",
    numeric_id: int = 12001,
    port: int = 19001,
    *,
    signing_key: Path | None = None,
    first_party_socket_bridge: bool = False,
    data_version: int | None = None,
    min_data_version: int | None = None,
) -> tuple[Path, Path, str]:
    """Return a signed single-plugin catalog, an external trust anchor, and its fingerprint."""
    key_path = signing_key or work_dir / "keys" / "test-signing.pem"
    catalog_dir = work_dir / "catalog"
    pub_key = work_dir / "keys" / "public.pem"
    fingerprint = ensure_signing_key(key_path, pub_key, create=True)
    catalog_dir.mkdir(parents=True, exist_ok=True)
    (catalog_dir / "repository-public.pem").write_bytes(pub_key.read_bytes())
    (catalog_dir / "repository-public.sha256").write_text(fingerprint + "\n", encoding="ascii")

    src_bundle = work_dir / f"src-{plugin_id}-{version}"
    (src_bundle / "runtime").mkdir(parents=True, exist_ok=True)
    (src_bundle / "ui").mkdir(parents=True, exist_ok=True)
    (src_bundle / "config").mkdir(parents=True, exist_ok=True)
    (src_bundle / "runtime" / "server.py").write_text(f"# {plugin_id} {version}\n", encoding="utf-8")
    (src_bundle / "ui" / "index.html").write_text(f"<h1>{plugin_id} {version}</h1>\n", encoding="utf-8")
    icon_bytes = (REPO_ROOT / "adapters/devicemanager/assets/devicemanager.png").read_bytes()
    (src_bundle / "icon").write_bytes(icon_bytes)
    service_name = f"xiaomi-{plugin_id}.service"
    nginx_name = f"xiaomi-{plugin_id}.conf"
    (src_bundle / "config" / service_name).write_text("[Service]\nEnvironment=NAS_USER=__NAS_USER_ID__\n", encoding="utf-8")
    (src_bundle / "config" / nginx_name).write_text("# user=__NAS_USER_ID__ uid=__NAS_UID__\n", encoding="utf-8")

    manifest = {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": "示例插件",
        "version": version,
        "pluginId": numeric_id,
        "port": port,
        "paths": {"releaseRoot": f"/data/plugin/{plugin_id}", "uiKey": plugin_id, "iconName": f"{plugin_id}.icon"},
        "service": service_name,
        "nginx": nginx_name,
        "healthPath": "/healthz",
        "registry": {"icon": f"/icon/{plugin_id}.icon", "frontend": {"title": "示例插件", "type": "url", "sortid": numeric_id}, "info": {"tags": ["tool"], "publisher": "community"}},
    }
    if first_party_socket_bridge:
        manifest["firstPartySocketBridge"] = True
    if data_version is not None:
        manifest["dataVersion"] = data_version
    if min_data_version is not None:
        manifest["minDataVersion"] = min_data_version
    validate_manifest(manifest)
    (src_bundle / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    bundle_rel = f"bundles/{plugin_id}-{version}.bundle.zip"
    sig_rel = f"{bundle_rel}.sig"
    icon_rel = f"icons/{plugin_id}.png"
    bundle_file = catalog_dir / bundle_rel
    sig_file = catalog_dir / sig_rel
    icon_file = catalog_dir / icon_rel
    icon_file.parent.mkdir(parents=True, exist_ok=True)
    icon_file.write_bytes(icon_bytes)
    pack_deterministic_zip(src_bundle, bundle_file)
    sign_detached(bundle_file, key_path, sig_file)

    catalog = {
        "schemaVersion": 1,
        "name": "测试插件目录",
        "generatedAt": 1762420000,
        "packages": [{
            "id": plugin_id, "name": "示例插件", "version": version, "summary": "离线隔离验证包",
            "category": "files", "navigation": {"entryPath": f"/plugin/u10001/{plugin_id}/index.html#/"},
            "bundle": bundle_rel, "signature": sig_rel, "sha256": sha256_digest(bundle_file),
            "icon": icon_rel, "channel": "stable",
        }],
    }
    if first_party_socket_bridge:
        catalog["packages"][0]["firstPartySocketBridge"] = True
    if data_version is not None:
        catalog["packages"][0]["dataVersion"] = data_version
    if min_data_version is not None:
        catalog["packages"][0]["minDataVersion"] = min_data_version
    catalog_path = catalog_dir / "catalog.json"
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sign_detached(catalog_path, key_path, catalog_dir / "catalog.json.sig")
    checksums = "".join(
        f"{sha256_digest(p)}  {p.relative_to(catalog_dir).as_posix()}\n"
        for p in sorted(catalog_dir.rglob("*")) if p.is_file()
    )
    (catalog_dir / "SHA256SUMS.txt").write_text(checksums, encoding="ascii")
    return catalog_dir, pub_key, fingerprint


def snapshot_tree(root: Path) -> dict[str, bytes | None]:
    snap: dict[str, bytes | None] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        snap[rel] = p.read_bytes() if (p.is_file() and not p.is_symlink()) else None
    return snap


class FakeNotifier:
    """Reusable in-memory notification reporter double for backend tests."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []
        self.titles: list[str] = []
        self.closed = False

    def upsert(self, nid: str, **kwargs: Any) -> int:
        self.events.append(("upsert", nid, kwargs))
        if "title" in kwargs:
            self.titles.append(str(kwargs["title"]))
        return len(self.events)

    def remove(self, nid: str) -> int:
        self.events.append(("remove", nid, {}))
        return len(self.events)

    def close(self, timeout: float = 1.5) -> None:
        self.closed = True


def mtls_gateway_headers(
    user_id: str = "u10001",
    *,
    proxy_token: str | None = None,
    client_cn: str | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build standard trusted-gateway mTLS headers for plugin HTTP/WSGI tests."""
    cn = client_cn or f"CN=nas.{user_id.removeprefix('u')}.client"
    headers = {
        "X-Xiaomi-Client-Verify": "SUCCESS",
        "X-Xiaomi-Client-DN": cn,
        "X-Xiaomi-Authenticated-User": user_id,
    }
    if proxy_token is not None:
        headers["X-Xiaomi-Proxy-Token"] = proxy_token
    if extra:
        headers.update(extra)
    return headers


def call_wsgi_app(
    app: Callable[..., Any],
    method: str,
    path: str,
    body: Any = None,
    *,
    headers: dict[str, str] | None = None,
    query_string: str = "",
) -> tuple[int, dict[str, str], bytes]:
    """Invoke a PEP 3333 WSGI callable and return (status_code, headers_dict, raw_body)."""
    import io

    if query_string == "" and "?" in path:
        path, query_string = path.split("?", 1)
    if body is None:
        raw = b""
        default_ctype = ""
    elif isinstance(body, (bytes, bytearray)):
        raw = bytes(body)
        default_ctype = "application/octet-stream"
    elif isinstance(body, str):
        raw = body.encode("utf-8")
        default_ctype = "text/plain; charset=utf-8"
    else:
        raw = json.dumps(body).encode("utf-8")
        default_ctype = "application/json"

    env: dict[str, Any] = {
        "REQUEST_METHOD": method.upper(),
        "PATH_INFO": path,
        "QUERY_STRING": query_string,
        "CONTENT_LENGTH": str(len(raw)),
        "wsgi.input": io.BytesIO(raw),
    }
    if default_ctype:
        env["CONTENT_TYPE"] = default_ctype
    for k, v in (headers or {}).items():
        upper = k.upper().replace("-", "_")
        if upper == "CONTENT_TYPE":
            env["CONTENT_TYPE"] = v
        elif upper == "CONTENT_LENGTH":
            env["CONTENT_LENGTH"] = v
        else:
            env[f"HTTP_{upper}"] = v

    captured: dict[str, Any] = {}

    def _start_response(status: str, resp_headers: list[tuple[str, str]], _exc_info: Any = None) -> None:
        captured["status"] = int(status.split(" ", 1)[0])
        captured["headers"] = dict(resp_headers)

    chunks = list(app(env, _start_response))
    return captured["status"], captured["headers"], b"".join(chunks)


def call_wsgi_json(
    app: Callable[..., Any],
    method: str,
    path: str,
    body: Any = None,
    *,
    headers: dict[str, str] | None = None,
    query_string: str = "",
) -> tuple[int, dict[str, Any]]:
    """Invoke a WSGI callable and decode its JSON response body."""
    status, _hdrs, raw = call_wsgi_app(
        app, method, path, body, headers=headers, query_string=query_string
    )
    return status, json.loads(raw.decode("utf-8")) if raw else {}
