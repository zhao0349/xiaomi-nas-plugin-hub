"""Preview an independent project locally without a NAS or signing key."""
import os
from pathlib import Path
from importlib import resources
import secrets

from .runtime import Request, ThreadedWSGIServer, plugin_application, response, run_server


def preview(project: Path, port: int):
    from .cli import project_manifest

    project = project.resolve()
    manifest = project_manifest(project)
    plugin = manifest["id"]
    for key, name in (("XMHUB_DATA_DIR", "data"), ("XMHUB_STATE_DIR", "state")):
        os.environ[key] = str(project / ".xmhub-dev" / name)
    owner, token = "u10001", secrets.token_urlsafe(32)

    def create_server(backend, defer_update, *, resolve_media=None):
        app = plugin_application(
            plugin,
            owner,
            token,
            project / "ui",
            backend,
            defer_update=defer_update,
            resolve_media=resolve_media,
        )
        server = ThreadedWSGIServer(("127.0.0.1", port), Request)
        host = f"127.0.0.1:{server.server_port}"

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
            if not (environ["PATH_INFO"] == "/healthz" and environ["REQUEST_METHOD"] == "GET"):
                environ["PATH_INFO"] = f"/plugin/{owner}/{plugin}" + environ["PATH_INFO"]
            return app(environ, start)

        server.set_app(local)
        return server

    def announce(server):
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)

    run_server(
        plugin,
        project,
        create_server,
        start_log_fields={"preview": True},
        on_started=announce,
    )
