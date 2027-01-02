"""Run the packaged Songloft and its MIoT extension as the NAS data owner."""
import http.client
import hmac
import ipaddress
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time

RUNTIME = Path(__file__).resolve().parent.parent
_sl_vendor = RUNTIME / "_vendor"
if _sl_vendor.is_dir() and str(_sl_vendor) not in sys.path:
    sys.path.insert(0, str(_sl_vendor))
from hub.security import (atomic_write_private_bytes, atomic_write_private_json, ensure_private_dir,
                          read_private_json, read_regular_file_bytes, resolve_data_owner_identity)

ENGINE_PORT = 18126
MIOT_VERSION = "2026.12.21.0-hub.3"
MANAGED_SHUTDOWN_SECONDS = 29.0  # Leave time before the systemd 30s stop limit.


class _EngineHTTPError(RuntimeError):
    def __init__(self, path, status):
        super().__init__(f"Songloft 接口 {path} 返回 HTTP {status}")
        self.http_status = status


class _EngineResponseError(RuntimeError):
    def __init__(self, reason):
        super().__init__("Songloft 引擎返回了无效的响应，请稍后重试")
        self.reason = reason


def _call(port, method, path, *, token=None, data=None, content_type="application/json", timeout=10):
    """Internal calls never use system proxies or follow redirects with credentials."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    headers = {"Content-Type": content_type}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        conn.request(method, "/api/v1/" + path, body=data, headers=headers)
        response = conn.getresponse()
        if response.status >= 300:
            raise _EngineHTTPError(path, response.status)
        try:
            return json.loads(response.read())
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise _EngineResponseError("invalid_json") from None
    finally:
        conn.close()


def _activate_miot(port, password, package):
    session = _call(port, "POST", "auth/login", data=json.dumps({
        "username": "admin", "password": password,
    }).encode())
    token = session.get("access_token") if isinstance(session, dict) else None
    if not isinstance(token, str) or not token:
        raise _EngineResponseError("invalid_login_response")
    try:
        result = _call(port, "GET", "jsplugins/", token=token)
        plugins = result.get("plugins") if isinstance(result, dict) else None
        if not isinstance(plugins, list):
            raise _EngineResponseError("invalid_plugin_list")
        plugin = None
        for row in plugins:
            if not isinstance(row, dict) or not isinstance(row.get("entry_path"), str):
                raise _EngineResponseError("invalid_plugin_list")
            if row["entry_path"] == "miot":
                plugin = row
                break
        if plugin is not None and not isinstance(plugin.get("version"), str):
            raise _EngineResponseError("invalid_plugin_response")
        if plugin is None or plugin["version"] != MIOT_VERSION:
            boundary = secrets.token_hex(16)
            head = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                    'filename="miot.jsplugin.zip"\r\nContent-Type: application/zip\r\n\r\n')
            body = head.encode() + package.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
            result = _call(port, "POST", "jsplugins/upload", token=token, data=body,
                           content_type="multipart/form-data; boundary=" + boundary, timeout=40)
            if not isinstance(result, dict) or "success" not in result:
                raise _EngineResponseError("invalid_upload_response")
            if result["success"] != 1:
                raise RuntimeError("Songloft 未能安装随包的小爱音箱组件")
            results = result.get("results")
            if not isinstance(results, list) or not results or not isinstance(results[0], dict):
                raise _EngineResponseError("invalid_upload_response")
            plugin = results[0].get("plugin")
        if not isinstance(plugin, dict) or not isinstance(plugin.get("status"), str):
            raise _EngineResponseError("invalid_plugin_response")
        if plugin["status"] != "active":
            plugin_id = plugin.get("id")
            if type(plugin_id) not in (str, int):
                raise _EngineResponseError("invalid_plugin_response")
            try:
                plugin_id = int(plugin_id)
            except ValueError:
                raise _EngineResponseError("invalid_plugin_response") from None
            _call(port, "POST", f"jsplugins/{plugin_id}/enable", token=token, timeout=40)
    finally:
        _call(port, "POST", "auth/logout", token=token)


class Engine:
    def __init__(self, *, log_event=None):
        self.log_event = log_event
        self._launch_context = {}
        self._launch_failure = None
        self.state_dir = Path("/data/backup/plugins/songloft/state")
        self.child_dir = Path("/run/xiaomi-songloft-engine-state")
        self.base_url = f"http://127.0.0.1:{ENGINE_PORT}"
        self._speaker_key = secrets.token_bytes(32)
        self.process = None
        self.error = ""
        self.lock = threading.RLock()
        self.closed = threading.Event()
        self._shutdown_deadline = None
        self.monitor = None
        self.enabled = True

    def _emit(self, level, event, **fields):
        if self.log_event is not None:
            try:
                self.log_event(level, event, **fields)
            except Exception:
                pass  # Diagnostics must not change engine availability.

    def _record_launch_failure(self, exc):
        if self.closed.is_set():
            return  # EOF during service shutdown is not a startup failure.
        self.error = str(exc)
        fields = {**self._launch_context, "exc_type": type(exc).__name__}
        errno = getattr(exc, "errno", None) or getattr(exc.__cause__, "errno", None)
        if errno is not None:
            fields["errno"] = errno
        if isinstance(exc, _EngineHTTPError):
            fields["http_status"] = exc.http_status
        if isinstance(exc, _EngineResponseError):
            fields["reason"] = exc.reason
        if fields != self._launch_failure:
            self._launch_failure = fields
            self._emit(logging.WARNING, "songloft_engine_start_failed", persist=True, **fields)

    @property
    def login_password(self):
        with self.lock:
            path = self.state_dir / "admin-password"
            try:
                password = read_regular_file_bytes(path, 128).decode("ascii").strip()
            except FileNotFoundError:
                password = secrets.token_urlsafe(32)
                atomic_write_private_bytes(path, password.encode("ascii"))
            if len(password) < 24:
                raise RuntimeError("Songloft 的本机管理员凭据不完整")
            return password

    def local_media_url(self, server_url, song_id, renderer_ip):
        """Authorize this renderer to fetch this track, including HTTP Range retries."""
        if type(song_id) is not int or song_id < 1:
            raise ValueError("Invalid Songloft track")
        host = str(ipaddress.IPv4Address(renderer_ip))
        path = f"/api/v1/songs/{song_id}/play"
        expiry = str(int(time.time()) + 86400)
        message = f"{host}\n{path}\n{expiry}".encode("ascii")
        signature = hmac.digest(self._speaker_key, message, "sha256").hex()
        return f"{server_url.rstrip('/')}{path}?hub_ticket={expiry}.{signature}"

    def _alive(self):
        return self.process is not None and self.process.poll() is None

    def state(self):
        with self.lock:
            return {"running": self._alive(), "enabled": self.enabled, "error": self.error, "port": ENGINE_PORT}

    def restore(self):
        """Start after service launch and retry while waiting for the owner's pool."""
        with self.lock:
            if self.monitor is None:
                ensure_private_dir(self.state_dir)
                self.enabled = read_private_json(self.state_dir / "enabled.json", True) is True
                self.monitor = threading.Thread(target=self._supervise, name="songloft-engine", daemon=True)
                self.monitor.start()

    def _supervise(self):
        while not self.closed.is_set():
            with self.lock:
                if self.enabled and not self._alive():
                    try:
                        self._launch()
                    except (OSError, ValueError, RuntimeError, http.client.HTTPException) as exc:
                        self._record_launch_failure(exc)
            self.closed.wait(10)

    def start(self):
        with self.lock:
            self.enabled = True
            atomic_write_private_json(self.state_dir / "enabled.json", True)
            try:
                self._launch()
            except (OSError, ValueError, RuntimeError, http.client.HTTPException) as exc:
                self._record_launch_failure(exc)
                raise
            return self.state()

    def stop(self):
        with self.lock:
            self.enabled = False
            atomic_write_private_json(self.state_dir / "enabled.json", False)
            self._stop_child()
            self.error = ""
            self._launch_failure = None
            return self.state()

    @staticmethod
    def _signal_child(child):
        if child is not None:
            try:
                child.stdin.close()  # Songloft consumes EOF as a stop request.
            except (OSError, ValueError):
                pass

    def begin_shutdown(self):
        if self._shutdown_deadline is None:
            self._shutdown_deadline = time.monotonic() + MANAGED_SHUTDOWN_SECONDS
        self.closed.set()
        # The launch/health loop holds self.lock; do not wait for it before
        # sending EOF. _launch checks closed again after publishing a child.
        self._signal_child(self.process)

    def close(self):
        self.begin_shutdown()
        with self.lock:
            self._stop_child()

    def _stop_child(self):
        child = self.process
        self.process = None
        if child is None:
            return
        self._signal_child(child)
        timeout = 17.0
        if self._shutdown_deadline is not None:
            timeout = min(timeout, max(0.0, self._shutdown_deadline - time.monotonic()))
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()

    def _launch(self):
        if self._alive() or self.closed.is_set():
            return
        self._launch_context = {"stage": "prepare"}
        restarted = self.process is not None
        if restarted:
            rc = self.process.poll()
            if rc is not None:
                self._emit(logging.WARNING, "songloft_engine_unexpected_exit", persist=True, rc=rc)
        self._stop_child()
        self._launch_context["stage"] = "pool"
        owner = os.environ["NAS_USER_ID"]
        data_root = Path("/nas/pool0") / ("u" + owner.removeprefix("u")) / "data"
        identity = resolve_data_owner_identity(data_root)
        if not identity:
            raise RuntimeError("等待 NAS 机主的数据池挂载")
        self._launch_context["stage"] = "state"
        physical = self.state_dir / "engine"
        if not self.child_dir.is_dir() or not self.child_dir.samefile(physical):
            raise RuntimeError("Songloft 引擎状态目录尚未挂载")
        uid, gid, groups = identity
        os.chown(physical, uid, gid, follow_symlinks=False)
        # Never send our admin password to another service already using this port.
        self._launch_context["stage"] = "port"
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", ENGINE_PORT))
            except OSError as exc:
                raise RuntimeError(f"Songloft 媒体端口 {ENGINE_PORT} 已被占用") from exc
        self._launch_context["stage"] = "credentials"
        password = self.login_password
        env = {"HOME": str(self.child_dir), "PATH": "/usr/bin:/bin", "TZ": "Asia/Shanghai",
               "GOMEMLIMIT": "320MiB", "ADMIN_USERNAME": "admin", "ADMIN_PASSWORD": password,
               "XMHUB_SPEAKER_KEY": self._speaker_key.hex()}
        self._launch_context["stage"] = "spawn"
        self.process = subprocess.Popen(
            [str(RUNTIME / "bin/songloft"), "-port", str(ENGINE_PORT),
             "-db", str(self.child_dir / "songloft.db"), "-parent-watch-stdin"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=self.child_dir, env=env, user=uid, group=gid, extra_groups=groups, umask=0o077,
        )
        try:
            self._launch_context["stage"] = "health"
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                if self.closed.is_set():
                    raise RuntimeError("Songloft 正在停止")
                rc = self.process.poll()
                if rc is not None:
                    self._launch_context["rc"] = rc
                    raise RuntimeError("Songloft 引擎启动后退出，请检查状态目录和媒体端口")
                try:
                    _call(ENGINE_PORT, "GET", "health", timeout=1)
                    break
                except (OSError, http.client.HTTPException):
                    self.closed.wait(0.25)
            else:
                raise RuntimeError("等待 Songloft 启动超时")
            if self.closed.is_set():
                raise RuntimeError("Songloft 正在停止")
            self._launch_context["stage"] = "miot"
            _activate_miot(ENGINE_PORT, password, RUNTIME / "miot.jsplugin.zip")
            if self.closed.is_set():
                raise RuntimeError("Songloft 正在停止")
            self.error = ""
            self._emit(logging.INFO, "songloft_engine_ready", persist=True,
                       recovered=restarted or self._launch_failure is not None)
            self._launch_failure = None
        except Exception:
            self._stop_child()
            raise
