"""Exercise actual Hub HTTP handlers and the SDK adapter with isolated socket pairs."""

import copy
import http.client
import io
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from wsgiref.simple_server import make_server

from hub import native_entry
from hub.installer import HubInstaller
from hub.media_reader import open_beneath, parts
from hub.server import HubRequestHandler, HubWebServer
from plugin_sdk.runtime import Request, plugin_application
from tests.test_nvr_media import SAMPLE_MP4


def pair(server, handler):
    client, peer = socket.socketpair()
    client.settimeout(5)

    def run():
        with peer:
            handler(peer, ("127.0.0.1", 0), server)

    threading.Thread(target=run, daemon=True).start()
    return client


@unittest.skipUnless(os.name == "posix", "NAS file permissions")
class ExtensionPlayback(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.owner = "u10001"
        inst = HubInstaller(root / "catalog", root / "key", self.owner, root=root, execute_system=False)
        self.lan = HubWebServer(("127.0.0.1", 0), inst)
        self.addCleanup(self.lan.server_close)
        password = secrets.token_urlsafe()
        self.lan.lan_auth.reset_password(password)
        self.app = copy.copy(self.lan)
        self.app.is_unix_socket = self.app.trusted_proxy = True
        self.app.cgi_proxy_token = secrets.token_urlsafe()
        self.state = dict(managed=True, signatureStatus="thirdParty", userId=self.owner,
                          mediaInstallId=secrets.token_hex(16), nativeProjected=True,
                          manifest=dict(id="gallery", pluginId=59014, entry={"type": "unix-http"},
                                        media="media.file.v1"))
        self.state_path = inst.state_dir / "gallery.json"
        self.state_path.write_text(json.dumps(self.state))
        desc = native_entry.build_plugin_projection_descriptor(self.state["manifest"])
        inst.native_projections_file.write_text(json.dumps({"xmhubapp59014": desc}))
        key = secrets.token_urlsafe()
        key_file = root / "data/plugin/gallery/gateway-proxy-token"
        key_file.parent.mkdir()
        key_file.write_text(key)
        self.prefix = "/apps/gallery/_hub/media/"
        self.movie = root / "movies/movie.mp4"
        self.movie.parent.mkdir()
        self.movie.write_bytes(SAMPLE_MP4)
        self.permitted = True

        def resolve(owner, asset):
            if self.permitted and owner == self.owner and asset == "clip":
                return {"path": "movie.mp4", "version": "v1"}

        app = plugin_application("gallery", self.owner, key, root, None, resolve_media=resolve)
        wsgi = make_server("127.0.0.1", 0, app, handler_class=Request)
        self.addCleanup(wsgi.server_close)

        def connect(conn):
            if conn.socket_path == native_entry.SOCKET:
                conn.sock = pair(self.app, HubRequestHandler)
            else:
                self.assertEqual(conn.socket_path, str(root / "run/xmhub-gallery/http.sock"))
                conn.sock = pair(wsgi, Request)

        def open_file(pool, owner, folder, path=None):
            self.assertEqual((owner, folder), (self.owner, "movies"))
            target = self.movie.parent if path is None else self.movie.parent / path
            return [1, 2], os.open(target, os.O_RDONLY)

        self.enterContext(patch.object(native_entry.UnixConnection, "connect", connect))
        self.enterContext(patch.object(self.lan.extension_media.reader, "open", open_file))
        status, _, raw = self.request("/api/auth/login", {"userId": self.owner, "password": password})
        self.assertEqual(status, 200, raw)
        auth = json.loads(raw)
        self.headers = {"X-Hub-Session": auth["sessionToken"], "X-CSRF-Token": auth["csrfToken"]}
        self.assertEqual(self.request(self.prefix + "access", {"root": "movies"}, self.headers)[0], 200)

    def request(self, path, body=None, headers=None, server=None, method=None):
        conn = http.client.HTTPConnection("localhost")
        conn.sock = pair(server or self.lan, HubRequestHandler)
        try:
            conn.request(method or ("POST" if body is not None else "GET"), path,
                         None if body is None else json.dumps(body),
                         {"Content-Type": "application/json", **(headers or {})})
            r = conn.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        finally:
            conn.close()

    def grant(self):
        code, _, raw = self.request(self.prefix + "context", headers=self.headers)
        self.assertEqual(code, 200, raw)
        self.control = {**self.headers, "X-CSRF-Token": json.loads(raw)["csrf"]}
        code, headers, raw = self.request(self.prefix + "session", {"assetId": "clip"}, self.control)
        self.assertEqual(code, 200, raw)
        self.play = json.loads(raw)
        self.read = {**self.headers, "Cookie": headers["Set-Cookie"].split(";")[0]}
        return self.play["src"]

    def test_ranges_renew_close_and_revocation(self):
        self.assertEqual(self.request(self.prefix + "session", {"assetId": "clip"}, self.headers)[0], 403)
        url = self.grant()
        self.assertEqual(self.request(url, headers=self.headers)[0], 403)
        self.assertEqual(self.request(url, headers={"Cookie": self.read["Cookie"]})[0], 403)
        for value, expected in [("0-1", SAMPLE_MP4[:2]), ("9-", SAMPLE_MP4[9:]),
                                ("-19", SAMPLE_MP4[-19:]), ("2-999999", SAMPLE_MP4[2:])]:
            code, hdr, data = self.request(url, headers={**self.read, "Range": "bytes=" + value})
            self.assertEqual((code, data), (206, expected))
            self.assertEqual(int(hdr["Content-Length"]), len(expected))
        code, hdr, data = self.request(url, headers={**self.read, "Range": "bytes=0-1"}, method="HEAD")
        self.assertEqual((code, int(hdr["Content-Length"]), data), (200, len(SAMPLE_MP4), b""))
        code, hdr, data = self.request(url, headers={**self.read, "Range": "bytes=999999-"})
        self.assertEqual((code, hdr["Content-Range"], data), (416, f"bytes */{len(SAMPLE_MP4)}", b""))
        body = {"playId": self.play["playId"], "assetId": "clip"}
        renewed = self.request(self.prefix + "session", body, self.control)
        self.assertEqual(json.loads(renewed[2])["src"], url)
        self.assertEqual(self.request(self.prefix + "session", dict(body, close=True), self.control)[0], 200)
        self.assertEqual(self.request(url, headers=self.read)[0], 403)
        url = self.grant()
        self.permitted = False
        self.assertEqual(self.request(url, headers=self.read)[0], 403)
        self.permitted = True
        self.movie.write_bytes(SAMPLE_MP4 + b"!")
        self.assertEqual(self.request(url, headers=self.read)[0], 403)
        url = self.grant()
        self.assertEqual(self.request(self.prefix + "access", {"root": ""}, self.headers)[0], 200)
        self.assertEqual(self.request(url, headers=self.read)[0], 403)

    def test_native_gateway_market_and_pin(self):
        def gateway(path, csrf=None):
            body = b'{"assetId":"clip"}' if csrf else b""
            env = dict(USER=self.owner, REQUEST_URI=path, HTTP_HOST="localhost",
                       REQUEST_METHOD="POST" if body else "GET", HTTP_X_CSRF_TOKEN=csrf or "",
                       CONTENT_LENGTH=str(len(body)), CONTENT_TYPE="application/json")
            access = dict(user_id=self.owner, allowed_users=[self.owner])
            inst = self.lan.installer
            status, headers, raw = native_entry.page_request(
                env, io.BytesIO(body), access, inst.state_dir, self.app.cgi_proxy_token, inst.root)
            self.assertEqual(status, 200, raw)
            return json.loads(raw), dict(headers)

        for prefix in ("/plugin/10001/pluginhub/apps/gallery", "/plugin/u10001/xmhubapp59014"):
            base = prefix + "/_hub/media/"
            ctx, _ = gateway(base + "context")
            play, headers = gateway(base + "session", ctx["csrf"])
            self.assertIn("Path=" + play["src"] + ";", headers["Set-Cookie"])
            read = {"X-Xmhub-Media-Path": play["src"], "Cookie": headers["Set-Cookie"].split(";")[0],
                    "Range": "bytes=0-1"}

            def read_file():
                return self.request("/__xmhub_sdk_file", headers=read, server=self.app)

            status, _, raw = read_file()
            self.assertEqual((status, raw), (206, SAMPLE_MP4[:2]))
            if "xmhubapp" in prefix:
                self.state_path.write_text(json.dumps(dict(self.state, nativeProjected=False)))
                self.assertEqual(read_file()[0], 403)
            else:
                self.app.extension_media.logout()
                self.assertEqual(read_file()[0], 403)

    def test_firmware_media_dispatch(self):
        script = Path(__file__).resolve().parents[1] / "adapters/hub-store/native-media.cgi"
        for user, expected in [(self.owner, True), ("10001", True), ("", False), ("10002", False)]:
            output = subprocess.check_output(["sh", str(script)], env={
                "USER": user, "XMHUB_MEDIA_OWNER": "10001", "REQUEST_METHOD": "GET"})
            self.assertEqual(b"X-Accel-Redirect:" in output, expected)

    def test_expiry_scope_and_installation(self):
        url = self.grant()
        for wrong in (url.replace("/gallery/", "/another/"), "/plugin/u10002/pluginhub" + url,
                      "/plugin/u10001/pluginhub" + url):
            self.assertEqual(self.request(wrong, headers=self.read)[0], 403)
        self.assertEqual(self.request(url, headers={**self.read, "Range": "bytes=0-1,9-10"})[2], SAMPLE_MP4)
        self.assertEqual(self.request(url, headers={**self.read, "Range": "bytes=0-1", "If-Range": '"stale"'})[2],
                         SAMPLE_MP4)
        self.lan.extension_media.plays[self.play["playId"]].expires = 0
        self.assertEqual(self.request(url, headers=self.read)[0], 403)
        url = self.grant()
        self.state_path.write_text(json.dumps(dict(self.state, mediaInstallId=secrets.token_hex(16))))
        self.assertEqual(self.request(url, headers=self.read)[0], 403)
        self.state_path.write_text(json.dumps(dict(self.state, signatureStatus="unsigned")))
        self.assertEqual(self.request(self.prefix + "context", headers=self.headers)[0], 403)

    def test_unmounted_storage_and_symlink_denied(self):
        with self.assertRaises(PermissionError):
            open_beneath(self.movie.parent, self.owner, "movies", "movie.mp4")

        for value in ("../movie.mp4", "sub/../movie.mp4", "/movie.mp4", "sub//movie.mp4"):
            with self.assertRaises(ValueError):
                parts(value)
        pool = Path("/dev/shm")
        if not pool.is_mount() or not os.access(pool, os.W_OK):
            self.skipTest("no writable tmpfs mount")
        with tempfile.TemporaryDirectory(dir=pool) as tmp:
            user = Path(tmp)
            folder = user / "data" / "movies"
            folder.mkdir(parents=True)
            (folder / "movie.mp4").write_bytes(SAMPLE_MP4)
            (folder / "link.mp4").symlink_to(folder / "movie.mp4")
            (folder / "nested").symlink_to(folder)
            _, fd = open_beneath(pool, user.name, "movies", "movie.mp4")
            with os.fdopen(fd, "rb") as stream:
                self.assertEqual(stream.read(), SAMPLE_MP4)
            for path in ("link.mp4", "nested/movie.mp4"):
                with self.assertRaises(OSError):
                    open_beneath(pool, user.name, "movies", path)
