"""Serve a packaged UI and optional WSGI application behind the Hub's per-plugin socket."""
import hmac
import importlib
import json
import mimetypes
import os
from pathlib import Path
import socket
import socketserver
import sys
import threading
import time
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer
from wsgiref.util import FileWrapper


class UnixServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", 0
        self.setup_environ()

    def get_request(self):
        sock, _ = super().get_request()
        return sock, ("127.0.0.1", 0)


class Request(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass  # Application URLs may contain user data.


def response(start, status, body, content_type="text/plain; charset=utf-8"):
    start(status, [("Content-Type", content_type), ("Content-Length", str(len(body)))])
    return [body]


def _evaluate_defer_update(defer_update):
    if defer_update is None:
        return False, ""
    try:
        raw = defer_update()
    except Exception:
        return True, "插件状态检查异常，暂推迟更新"
    if isinstance(raw, dict):
        defer = bool(raw.get("deferUpdate"))
        reason = str(raw.get("deferReason") or "") if defer else ""
        return defer, reason[:120]
    if isinstance(raw, tuple) and len(raw) >= 2:
        defer = bool(raw[0])
        reason = str(raw[1] or "") if defer else ""
        return defer, reason[:120]
    return bool(raw), ""


def plugin_application(plugin_id, owner, token, ui, backend, *, defer_update=None):
    prefix = "/plugin/" + owner + "/" + plugin_id + "/"
    activity_lock = threading.Lock()
    last_user_activity_at = [None]

    def application(environ, start):
        path = environ["PATH_INFO"]
        method = environ["REQUEST_METHOD"]
        if path == "/healthz" and method == "GET":
            defer, reason = _evaluate_defer_update(defer_update)
            with activity_lock:
                last_act = last_user_activity_at[0]
            payload = {
                "ok": True,
                "service": f"xmhub-{plugin_id}",
                "deferUpdate": defer,
                "lastUserActivityAt": int(last_act) if last_act is not None else None,
            }
            if defer and reason:
                payload["deferReason"] = reason
            return response(
                start,
                "200 OK",
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
            )
        # Both gateway paths authenticate the owner and supply only this plugin's token.
        if (environ.get("HTTP_X_XIAOMI_AUTHENTICATED_USER") != owner
                or not any(hmac.compare_digest(environ.get(header, ""), token) for header in
                           ("HTTP_X_XIAOMI_PROXY_TOKEN", "HTTP_X_XIAOMI_LAN_PROXY_TOKEN"))):
            return response(start, "403 Forbidden", b"Forbidden")
        if not path.startswith(prefix):
            return response(start, "404 Not Found", b"Not found")
        route = path[len(prefix):]
        if route in ("", "index.html") or route.startswith("api/"):
            with activity_lock:
                last_user_activity_at[0] = time.time()
        if route.startswith("api/") and backend:
            environ["SCRIPT_NAME"] = prefix.rstrip("/")
            environ["PATH_INFO"] = "/" + route
            environ["REMOTE_USER"] = owner
            for name in tuple(environ):
                if name.startswith("HTTP_") and name not in ("HTTP_ACCEPT", "HTTP_ACCEPT_LANGUAGE"):
                    del environ[name]
            return backend(environ, start)
        if method not in ("GET", "HEAD"):
            return response(start, "405 Method Not Allowed", b"Method not allowed")
        file = (ui / (route or "index.html")).resolve()
        if not file.is_relative_to(ui) or not file.is_file():
            return response(start, "404 Not Found", b"Not found")
        mime_type = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        start("200 OK", [("Content-Type", mime_type), ("Content-Length", str(file.stat().st_size)),
                         ("X-Content-Type-Options", "nosniff")])
        return [] if method == "HEAD" else FileWrapper(file.open("rb"))
    return application


def main():
    program = Path(__file__).resolve().parent
    plugin_id = os.environ["XMHUB_PLUGIN_ID"]
    root = Path(os.environ["XMHUB_PLUGIN_ROOT"])
    socket_path = Path(os.environ["XMHUB_PLUGIN_SOCKET"])
    token = (root / "gateway-proxy-token").read_text(encoding="ascii").strip()
    if not token:
        raise ValueError("Missing plugin gateway token")
    backend = None
    defer_update = None
    if (program / "backend" / "app.py").is_file():
        sys.path.insert(0, str(program / "backend"))
        backend_mod = importlib.import_module("app")
        backend = backend_mod.application
        defer_update = getattr(backend_mod, "defer_update", None)
    app = plugin_application(
        plugin_id,
        os.environ["NAS_USER_ID"],
        token,
        program / "ui",
        backend,
        defer_update=defer_update,
    )
    if socket_path.is_socket():
        socket_path.unlink()
    UnixServer.address_family = socket.AF_UNIX
    with UnixServer(str(socket_path), Request) as server:
        socket_path.chmod(0o600)
        server.set_app(app)
        server.serve_forever()


if __name__ == "__main__":
    main()
