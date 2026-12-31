"""Preview an independent project locally without a NAS or signing key."""
import importlib
import os
from pathlib import Path
from importlib import resources
import secrets
import sys
from wsgiref.simple_server import make_server

from .runtime import Request, plugin_application, response


def preview(project: Path, port: int):
    from .cli import project_manifest

    project = project.resolve()
    manifest = project_manifest(project)
    plugin = manifest["id"]
    for key, name in (("XMHUB_DATA_DIR", "data"), ("XMHUB_STATE_DIR", "state")):
        os.environ[key] = str(project / ".xmhub-dev" / name)
    backend = None
    if (project / "backend/app.py").exists():
        sys.path.insert(0, str(project / "backend"))
        backend = importlib.import_module("app").application
    owner, token = "u10001", secrets.token_urlsafe(32)
    app = plugin_application(plugin, owner, token, project / "ui", backend)

    def local(environ, start):
        if environ.get("HTTP_HOST") != host:
            return response(start, "403 Forbidden", b"Open the local preview URL")
        if environ["REQUEST_METHOD"] == "POST" and environ.get("HTTP_ORIGIN") != "http://" + host:
            return response(start, "403 Forbidden", b"Open the local preview URL")
        if manifest.get("media") and environ["PATH_INFO"] == "/xmhub-media.js":
            helper = resources.files("plugin_sdk").joinpath("media.js").read_bytes()
            return response(start, "200 OK", helper, "application/javascript")
        environ["HTTP_X_XIAOMI_LAN_PROXY_TOKEN"] = token
        environ["HTTP_X_XIAOMI_AUTHENTICATED_USER"] = owner
        environ["PATH_INFO"] = f"/plugin/{owner}/{plugin}" + environ["PATH_INFO"]
        return app(environ, start)

    with make_server("127.0.0.1", port, local, handler_class=Request) as server:
        host = f"127.0.0.1:{server.server_port}"
        print("http://" + host + "/", flush=True)
        server.serve_forever()
