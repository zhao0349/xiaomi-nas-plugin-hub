"""Exercise the installed M5c services through their production Unix-socket entry points."""

from contextlib import contextmanager
import http.client
import io
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from hub.installer import HubInstaller
from hub.native_entry import MANAGED_APP_BRIDGES, page_request
from hub.server import HubWebServer
from scripts.build_catalog import build_catalog
from scripts.verify_release import verify_release_catalog
from tests.test_market_plugins import _create_fake_market_checkout, _create_fake_minas_checkout


def request(port, path, headers=None, payload=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET" if payload is None else "POST", path, payload, headers=headers or {})
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


@contextmanager
def installed_service(installer, work, pid):
    state = json.loads((installer.state_dir / f"{pid}.json").read_text())
    manifest = state["manifest"]
    assert manifest["firstPartySocketBridge"] is True
    release = installer.root / manifest["paths"]["releaseRoot"].lstrip("/")
    unit = (installer.root / "etc/systemd/system" / manifest["service"]).read_text()
    cmd = shlex.split(re.search(r"^ExecStart=(.+)$", unit, re.M)[1])
    cmd = [arg.replace(manifest["paths"]["releaseRoot"], str(release)) for arg in cmd]
    sock = str(work / pid / "http.sock")
    ui, expected_sock, session_header, cookie = MANAGED_APP_BRIDGES[pid]
    assert cmd[cmd.index("--unix-socket") + 1] == expected_sock
    assert int(cmd[cmd.index("--port") + 1]) == manifest["port"]
    cmd[cmd.index("--unix-socket") + 1] = sock
    cmd[cmd.index("--socket-group") + 1] = str(os.getgid())
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        probe_port = reservation.getsockname()[1]
    cmd[cmd.index("--port") + 1] = str(probe_port)
    cmd.extend(["--state-dir", str(work / pid / "state"), "--pool-mount", str(work / "pool")])
    if pid == "dockerctl":
        cmd.extend(["--compose-dir", str(work / pid / "compose")])
    env = os.environ.copy()
    for key, value in re.findall(r"^Environment=(\w+)=(.+)$", unit, re.M):
        env[key] = value.replace(manifest["paths"]["releaseRoot"], str(release))
    with subprocess.Popen([sys.executable, "-I", *cmd[1:]], env=env, cwd=work,
                          stderr=subprocess.PIPE, text=True) as child:
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if child.poll() is not None:
                    raise AssertionError(child.stderr.read())
                try:
                    if request(probe_port, "/healthz")[0] == 200:
                        break
                except OSError:
                    time.sleep(0.05)
            assert request(probe_port, "/api/tasks")[0] == 403
            with patch.dict(MANAGED_APP_BRIDGES, {pid: (ui, sock, session_header, cookie)}):
                yield
        finally:
            child.terminate()
            child.wait(timeout=10)


@unittest.skipUnless(os.name == "posix", "production services require Unix sockets and permissions")
class PackagedBackendTest(unittest.TestCase):
    def test_installed_services_through_native_and_lan_market(self):
        reads = {"dockerctl": "catalog", "pcbackup": "jobs", "motrix": "tasks",
                 "qbittorrent": "tasks", "115sync": "tasks", "aliyundrivesync": "tasks", "webdav": "tasks"}
        writes = {"dockerctl": "containers/action", "pcbackup": "jobs", "motrix": "tasks",
                  "qbittorrent": "tasks", "115sync": "tasks", "aliyundrivesync": "tasks", "webdav": "tasks"}
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            catalog = work / "catalog"
            build_catalog(minas_dir=_create_fake_minas_checkout(work), market_dir=_create_fake_market_checkout(work),
                          output_dir=catalog, signing_key=work / "signing.pem", create_key=True,
                          allow_unverified_source=True)
            self.assertEqual(verify_release_catalog(catalog, repo_root=None)["packageCount"], 8)
            installer = HubInstaller(catalog, catalog / "repository-public.pem", user_id="u10001",
                                     root=work / "nas", execute_system=False)
            access = {"user_id": installer.user_id, "allowed_users": [installer.user_id]}
            (installer.hub_root / "native-access.json").write_text(json.dumps(access))
            with HubWebServer(("127.0.0.1", 0), installer, "test-owner-password") as market:
                thread = threading.Thread(target=market.serve_forever)
                thread.start()
                try:
                    port = market.server_port
                    prefix = "/plugin/u10001/pluginhub"
                    login = request(port, prefix + "/api/auth/login", {"Content-Type": "application/json"},
                                    json.dumps({"userId": installer.user_id, "token": "test-owner-password"}))
                    self.assertEqual(login[0], 200)
                    hub_cookie = login[1]["Set-Cookie"].split(";", 1)[0]
                    for pid, read in reads.items():
                        with self.subTest(plugin=pid):
                            installer.install(pid)
                            with installed_service(installer, work, pid):
                                self.check_routes(installer, access, port, prefix, hub_cookie, pid, read, writes[pid])
                finally:
                    market.shutdown()
                    thread.join()

    def check_routes(self, installer, access, port, prefix, hub_cookie, pid, read, write_path):
        app = f"{prefix}/apps/{pid}"
        status, _, html = page_request(
            {"USER": installer.user_id, "REQUEST_URI": app + "/index.html"},
            io.BytesIO(), access, installer.state_dir, nas_root=installer.root)
        self.assertEqual(status, 200, html)
        self.assertIn(app.encode(), html)
        status, _, body = page_request({"USER": installer.user_id, "REQUEST_URI": f"{app}/api/{read}"},
                                       io.BytesIO(), access, installer.state_dir, nas_root=installer.root)
        self.assertEqual(status, 200, body)

        self.assertEqual(request(port, app + "/index.html")[0], 401)
        status, hdr, html = request(port, app + "/index.html", {"Cookie": hub_cookie})
        self.assertEqual(status, 200, html)
        self.assertIn(app.encode(), html)
        self.assertIn(f"Path={app}/", hdr["Set-Cookie"])
        auth = {"Cookie": hub_cookie + "; " + hdr["Set-Cookie"].split(";", 1)[0],
                "Content-Type": "application/json"}
        self.assertEqual(request(port, f"{app}/api/{read}", auth)[0], 200)
        write = f"{app}/api/{write_path}"
        self.assertEqual(request(port, write, auth, "{")[0], 403)
        auth["X-CSRF-Token"] = re.search(rb'name="csrf-token" content="([^"]+)"', html)[1].decode()
        self.assertEqual(request(port, write, auth, "{")[0], 400)
        # A LAN-issued child session must fail on the firmware channel.
        native = {"USER": installer.user_id, "REQUEST_URI": write, "REQUEST_METHOD": "POST",
                  "HTTP_COOKIE": auth["Cookie"], "HTTP_X_CSRF_TOKEN": auth["X-CSRF-Token"],
                  "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": "1"}
        self.assertEqual(page_request(native, io.BytesIO(b"{"), access,
                                      installer.state_dir, nas_root=installer.root)[0], 401)
