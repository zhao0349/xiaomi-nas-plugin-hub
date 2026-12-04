"""Serve a packaged UI and optional WSGI application behind the Hub's per-plugin socket."""
import hmac
import importlib
import mimetypes
import os
from pathlib import Path
import socket
import socketserver
import sys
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


def response(start, status, body):
    start(status, [("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", str(len(body)))])
    return [body]


def plugin_application(plugin_id, owner, token, ui, backend):
    prefix = "/plugin/" + owner + "/" + plugin_id + "/"

    def application(environ, start):
        path = environ["PATH_INFO"]
        method = environ["REQUEST_METHOD"]
        if path == "/healthz" and method == "GET":
            return response(start, "200 OK", b"ok")
        # Both gateway paths authenticate the owner and supply only this plugin's token.
        if (environ.get("HTTP_X_XIAOMI_AUTHENTICATED_USER") != owner
                or not any(hmac.compare_digest(environ.get(header, ""), token) for header in
                           ("HTTP_X_XIAOMI_PROXY_TOKEN", "HTTP_X_XIAOMI_LAN_PROXY_TOKEN"))):
            return response(start, "403 Forbidden", b"Forbidden")
        if not path.startswith(prefix):
            return response(start, "404 Not Found", b"Not found")
        route = path[len(prefix):]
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
    if (program / "backend" / "app.py").is_file():
        sys.path.insert(0, str(program / "backend"))
        backend = importlib.import_module("app").application
    app = plugin_application(plugin_id, os.environ["NAS_USER_ID"], token, program / "ui", backend)
    if socket_path.is_socket():
        socket_path.unlink()
    UnixServer.address_family = socket.AF_UNIX
    with UnixServer(str(socket_path), Request) as server:
        socket_path.chmod(0o600)
        server.set_app(app)
        server.serve_forever()


if __name__ == "__main__":
    main()
