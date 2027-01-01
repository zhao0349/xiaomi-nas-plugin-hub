"""Exercise actual Hub HTTP handlers and the SDK adapter with isolated socket pairs."""

from contextlib import closing
import copy
import errno
import http.client
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from wsgiref.simple_server import make_server

from hub import native_entry
from hub.installer import HubInstaller
from hub.media_file import send_file_range
from hub.media_reader import open_beneath, parts
from hub.server import HubRequestHandler, HubWebServer
from plugin_sdk.runtime import Request, plugin_application
from tests.test_nvr_media import SAMPLE_MP4


def pair(server, handler, *, send_buffer=None):
    client, peer = socket.socketpair()
    client.settimeout(5)
    if send_buffer is not None:
        peer.settimeout(3)
        peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, send_buffer)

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
        close_code, close_hdr, _ = self.request(self.prefix + "session", dict(body, close=True), self.control)
        self.assertEqual(close_code, 200)
        self.assertIn(f"Path={url};", close_hdr["Set-Cookie"])
        self.assertIn("Max-Age=0;", close_hdr["Set-Cookie"])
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

    def test_slots_isolation_and_csrf_refresh_on_renew(self):
        url = self.grant()
        em = self.lan.extension_media
        # Control requests (including close) must not block on saturated stream slots.
        held = [em.stream_slots.acquire(blocking=False) for _ in range(8)]
        self.assertTrue(all(held))
        try:
            old_timeout = em.slot_timeout
            em.slot_timeout = 0.05
            try:
                busy_code, busy_hdr, _ = self.request(url, headers=self.read)
                self.assertEqual(busy_code, 503)
                self.assertEqual(busy_hdr.get("Retry-After"), "1")
            finally:
                em.slot_timeout = old_timeout
            # Fresh CSRF from same scope can renew a long-running playback session.
            code, _, raw = self.request(self.prefix + "context", headers=self.headers)
            self.assertEqual(code, 200, raw)
            ctx2 = json.loads(raw)
            self.assertIn("csrfExpiresAt", ctx2)
            renew_headers = {**self.headers, "X-CSRF-Token": ctx2["csrf"]}
            body = {"playId": self.play["playId"], "assetId": "clip"}
            renew_code, _, renew_raw = self.request(self.prefix + "session", body, renew_headers)
            self.assertEqual(renew_code, 200, renew_raw)
            self.assertEqual(json.loads(renew_raw)["src"], url)
            # Closing succeeds even while all stream slots are occupied.
            close_code, close_hdr, _ = self.request(
                self.prefix + "session", dict(body, close=True), renew_headers,
            )
            self.assertEqual(close_code, 200)
            self.assertIn("Max-Age=0;", close_hdr["Set-Cookie"])
        finally:
            for _ in held:
                em.stream_slots.release()

    @unittest.skipUnless(sys.platform.startswith("linux") and hasattr(os, "sendfile"), "Linux sendfile")
    def test_slow_range_reader_resumes_without_repeating_a_prefix(self):
        data = bytes(range(251)) * 8192
        self.movie.write_bytes(data)
        url = self.grant()
        blocked = threading.Event()
        sendfile = os.sendfile

        def observe(*args):
            try:
                return sendfile(*args)
            except BlockingIOError:
                blocked.set()
                raise

        # The Hub sets a request timeout, which makes the fd nonblocking.
        # Withhold reads until the real socket buffer has filled.
        with patch("os.sendfile", observe), closing(http.client.HTTPConnection("localhost")) as conn:
            conn.sock = pair(self.lan, HubRequestHandler, send_buffer=4096)
            conn.request("GET", url, headers={**self.read, "Range": "bytes=37-2000000"})
            self.assertTrue(blocked.wait(2))
            response = conn.getresponse()
            self.assertEqual(response.status, 206)
            self.assertEqual(response.read(), data[37:2000001])

    def test_shared_server_and_health_only_isolation(self):
        shared = HubWebServer(("127.0.0.1", 0), self.lan.installer, shared_security_from=self.lan)
        self.addCleanup(shared.server_close)
        self.assertIs(shared.extension_media, self.lan.extension_media)
        self.assertFalse(shared._owns_extension_media)
        self.assertTrue(self.lan._owns_extension_media)
        health = HubWebServer(("127.0.0.1", 0), self.lan.installer, health_only=True)
        self.addCleanup(health.server_close)
        self.assertIsNone(health.extension_media)
        for path in ("/__xmhub_sdk_file", "/__xmhub_sdk_control"):
            self.assertEqual(self.request(path, server=health)[0], 403)

    def test_gateway_blocks_reserved_media_paths_and_cross_origin(self):
        access = dict(user_id=self.owner, allowed_users=[self.owner])
        inst = self.lan.installer
        for sub in ("/_hub/media", "/_hub/media/access", "/_hub/media/unknown", "/_hub/media/" + "a" * 32 + "/file"):
            env = dict(USER=self.owner, REQUEST_URI="/plugin/u10001/pluginhub/apps/gallery" + sub,
                       HTTP_HOST="localhost", REQUEST_METHOD="GET")
            status, _, _ = native_entry.page_request(
                env, io.BytesIO(), access, inst.state_dir, self.app.cgi_proxy_token, inst.root,
            )
            self.assertEqual(status, 403, sub)
        body = b'{"assetId":"clip"}'
        env = dict(USER=self.owner, REQUEST_URI="/plugin/u10001/pluginhub/apps/gallery/_hub/media/session",
                   HTTP_HOST="localhost", HTTP_ORIGIN="https://evil.example",
                   REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(body)), CONTENT_TYPE="application/json")
        status, _, _ = native_entry.page_request(
            env, io.BytesIO(body), access, inst.state_dir, self.app.cgi_proxy_token, inst.root,
        )
        self.assertEqual(status, 403)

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
            if expected:
                self.assertNotIn(b"Cache-Control:", output)
            else:
                self.assertIn(b"Cache-Control: no-store", output)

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
            cn_folder = user / "data" / "我的照片" / "视频"
            cn_folder.mkdir(parents=True)
            (cn_folder / "样片.mp4").write_bytes(SAMPLE_MP4)
            _, cn_fd = open_beneath(pool, user.name, "我的照片", "视频/样片.mp4")
            with os.fdopen(cn_fd, "rb") as stream:
                self.assertEqual(stream.read(), SAMPLE_MP4)


class MediaFileAndHelperTests(unittest.TestCase):
    def test_send_file_range_416_headers_and_sendfile_fallback(self):
        class StubHandler:
            def __init__(self, conn=None):
                self.command = "GET"
                self.connection = conn
                self.headers_sent = []
                self.status = None
                self.close_connection = False
                self.wfile = io.BytesIO()

            def send_response(self, status):
                self.status = status

            def send_header(self, k, v):
                self.headers_sent.append((k, v))

            def end_headers(self):
                pass

        h416 = StubHandler()
        send_file_range(h416, io.BytesIO(SAMPLE_MP4), "video/mp4", "inline", "bytes=999999-")
        hdrs = dict(h416.headers_sent)
        self.assertEqual(h416.status, 416)
        self.assertEqual(hdrs["Cache-Control"], "private, no-store")
        self.assertEqual(hdrs["X-Content-Type-Options"], "nosniff")

        if os.name == "posix" and hasattr(os, "sendfile"):
            with tempfile.NamedTemporaryFile() as tmp:
                tmp.write(SAMPLE_MP4)
                tmp.flush()
                sender, receiver = socket.socketpair()
                try:
                    receiver.settimeout(3)

                    class SockHandler(StubHandler):
                        def __init__(self, sock):
                            super().__init__(sock)
                            self.wfile = sock.makefile("wb")

                    sh = SockHandler(sender)
                    with open(tmp.name, "rb") as f:
                        send_file_range(sh, f, "video/mp4", "inline", "bytes=2-15")
                    sh.wfile.flush()
                    sender.shutdown(socket.SHUT_WR)
                    received = b"".join(iter(lambda: receiver.recv(4096), b""))
                    self.assertEqual(sh.status, 206)
                    self.assertEqual(received, SAMPLE_MP4[2:16])
                finally:
                    sender.close()
                    receiver.close()

            # EINVAL on sendfile falls back cleanly to userspace read/write.
            with tempfile.NamedTemporaryFile() as tmp:
                tmp.write(SAMPLE_MP4)
                tmp.flush()
                sender, receiver = socket.socketpair()
                try:
                    h_fb = StubHandler(sender)
                    with patch("os.sendfile", side_effect=OSError(errno.EINVAL, "no sendfile")):
                        with open(tmp.name, "rb") as f:
                            send_file_range(h_fb, f, "video/mp4", "inline", "bytes=0-11")
                    self.assertEqual(h_fb.status, 206)
                    self.assertEqual(h_fb.wfile.getvalue(), SAMPLE_MP4[:12])
                    # A filesystem may stop supporting sendfile partway through a range.
                    h_part = StubHandler(sender)
                    with patch("os.sendfile", side_effect=[4, OSError(errno.EINVAL, "fallback")]):
                        with open(tmp.name, "rb") as f:
                            send_file_range(h_part, f, "video/mp4", "inline", "bytes=2-15")
                    self.assertEqual(h_part.wfile.getvalue(), SAMPLE_MP4[6:16])
                finally:
                    sender.close()
                    receiver.close()

    def test_media_js_race_keepalive_and_host_bases(self):
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        script_path = Path(__file__).resolve().parents[1] / "plugin_sdk/media.js"
        harness = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeEnv({ baseURI, publicPath, prefix, fetchImpl }) {
  const docListeners = new Map();
  const winListeners = new Map();
  const timers = [];
  const doc = {
    baseURI,
    hidden: false,
    querySelector: sel => sel.includes('plugin-base-path') ? { content: prefix } : null,
    addEventListener: (k, fn) => docListeners.set(k, fn),
    removeEventListener: (k, fn) => { if (docListeners.get(k) === fn) docListeners.delete(k); },
  };
  const win = {
    __MICRO_APP_PUBLIC_PATH__: publicPath,
    addEventListener: (k, fn) => winListeners.set(k, fn),
    removeEventListener: (k, fn) => { if (winListeners.get(k) === fn) winListeners.delete(k); },
  };
  const ctx = {
    window: win,
    globalThis: win,
    document: doc,
    URL,
    WeakMap,
    Date,
    Math,
    Error,
    setTimeout: (fn, ms) => { const id = { fn, ms, cleared: false }; timers.push(id); return id; },
    clearTimeout: id => { if (id) id.cleared = true; },
    fetch: fetchImpl,
  };
  vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
  return { api: win.xmhubMedia, ctx, doc, docListeners, winListeners, timers };
}

function makeVideo() {
  const listeners = new Map();
  return {
    src: '',
    controls: false,
    playsInline: false,
    pause() {},
    removeAttribute(k) { if (k === 'src') this.src = ''; },
    load() {},
    addEventListener(k, fn) { listeners.set(k, fn); },
    removeEventListener(k, fn) { if (listeners.get(k) === fn) listeners.delete(k); },
  };
}

(async () => {
  // 1. Overlapping prepare() calls: first slow prepare must not overwrite second video src.
  const calls = [];
  let releaseFirst, markFirstInFlight;
  const firstGate = new Promise(r => { releaseFirst = r; });
  const firstInFlight = new Promise(r => { markFirstInFlight = r; });
  const env = makeEnv({
    baseURI: 'https://nas.local:18443/apps/gallery/',
    prefix: '/apps/gallery',
    fetchImpl: async (url, opts) => {
      calls.push({ url: url.toString(), opts });
      if (url.pathname.endsWith('/context')) {
        return { ok: true, json: async () => ({ csrf: 'tok', lan: true, csrfExpiresAt: Math.floor(Date.now() / 1000) + 3600 }) };
      }
      const body = JSON.parse(opts.body);
      if (body.close) return { ok: true, json: async () => ({ ok: true }) };
      if (body.assetId === 'slow') {
        markFirstInFlight();
        await firstGate;
        return { ok: true, json: async () => ({ src: '/apps/gallery/_hub/media/' + '1'.repeat(32) + '/file', playId: '1'.repeat(32), ttlSec: 600, expiresAt: Math.floor(Date.now() / 1000) + 600 }) };
      }
      return { ok: true, json: async () => ({ src: '/apps/gallery/_hub/media/' + '2'.repeat(32) + '/file', playId: '2'.repeat(32), ttlSec: 600, expiresAt: Math.floor(Date.now() / 1000) + 600 }) };
    },
  });
  const video = makeVideo();
  const p1 = env.api.prepare(video, 'slow');
  await firstInFlight;
  const p2 = env.api.prepare(video, 'fast');
  const close2 = await p2;
  releaseFirst();
  await p1;
  assert.match(video.src, /2{32}\/file$/);
  const closeSlow = calls.find(c => c.opts?.body && JSON.parse(c.opts.body).playId === '1'.repeat(32) && JSON.parse(c.opts.body).close);
  assert.ok(closeSlow, 'slow stale session should be closed immediately');
  assert.equal(closeSlow.opts.keepalive, true);
  assert.equal(await env.api.accessUrl(), 'https://nas.local:18443/apps/gallery/_hub/media/access');
  close2();
  assert.equal(video.src, '');
  assert.equal(env.docListeners.size, 0);
  assert.equal(env.winListeners.size, 0);

  // 2. Host-provided micro-app base URL & transient refresh retry.
  let sessionCount = 0;
  let errors = 0;
  const micro = makeEnv({
    baseURI: 'file:///app/index.html',
    publicPath: 'https://desktop.local/plugin/u10001/xmhubapp59014/',
    prefix: '/plugin/u10001/xmhubapp59014',
    fetchImpl: async (url, opts) => {
      assert.equal(url.origin, 'https://desktop.local');
      if (url.pathname.endsWith('/context')) {
        return { ok: true, json: async () => ({ csrf: 'tok', lan: false, csrfExpiresAt: Math.floor(Date.now() / 1000) + 3600 }) };
      }
      const body = JSON.parse(opts.body);
      if (body.close) return { ok: true, json: async () => ({ ok: true }) };
      sessionCount++;
      if (sessionCount === 2) return { ok: false, status: 503, json: async () => ({}) };
      return { ok: true, json: async () => ({ src: '/plugin/u10001/xmhubapp59014/_hub/media/' + '3'.repeat(32) + '/file', playId: '3'.repeat(32), ttlSec: 600, expiresAt: Math.floor(Date.now() / 1000) + 600 }) };
    },
  });
  const v2 = makeVideo();
  const stop2 = await micro.api.prepare(v2, 'clip', () => { errors++; });
  assert.equal(await micro.api.accessUrl(), null);
  const firstTimer = micro.timers.find(t => !t.cleared);
  assert.ok(firstTimer);
  firstTimer.fn();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(errors, 0, 'transient 503 should retry instead of stopping playback');
  const retryTimer = micro.timers.find(t => !t.cleared && t !== firstTimer);
  assert.ok(retryTimer, 'retry timer should be scheduled');
  assert.equal(retryTimer.ms, 2000);
  retryTimer.fn();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(sessionCount, 3);
  stop2();

  // 3. Leave the actual sample UI while a grant is in flight, then reopen it.
  const prefix = '/apps/gallery';
  const pending = [], requested = [];
  const closed = [];
  const sample = makeEnv({
    baseURI: 'https://nas.local/apps/gallery/', prefix,
    fetchImpl: async (url, opts) => {
      const reply = json => ({ ok: true, json: async () => json });
      if (url.pathname.endsWith('/context')) return reply({ csrf: 'tok', lan: true });
      const body = JSON.parse(opts.body);
      if (body.close) { closed.push(body.playId); return reply({ ok: true }); }
      requested.push(body.assetId);
      return new Promise(resolve => pending.push((playId, ttlSec = 600) => resolve(reply({
        playId, src: prefix + '/_hub/media/' + playId + '/file', ttlSec,
        expiresAt: Math.floor(Date.now() / 1000) + ttlSec,
      }))));
    },
  });
  const tick = () => new Promise(resolve => setImmediate(resolve));
  const ui = { video: makeVideo(), output: {}, '#open': {}, '#close': {}, '#sample': { value: 'sample' }, a: {} };
  const query = sample.doc.querySelector;
  sample.doc.querySelector = sel => ui[sel] || query(sel);
  vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), sample.ctx);
  const opening = ui['#open'].onclick();
  await tick();
  sample.winListeners.get('pagehide')();
  pending.shift()('4'.repeat(32));
  await opening;
  assert.equal(ui.video.src, '', 'late grant after pagehide must not attach the video');
  assert.deepEqual(closed, ['4'.repeat(32)]);
  assert.equal(ui['#close'].disabled, true);
  assert.equal(ui['#open'].disabled, false);
  assert.ok(sample.timers.every(t => t.cleared));

  const again = ui['#open'].onclick();
  await tick();
  assert.equal(ui['#close'].disabled, false);
  ui['#close'].onclick();
  assert.equal(ui['#sample'].disabled, false);
  ui['#sample'].value = 'sample-mov';
  const reopened = ui['#open'].onclick();
  await tick();
  assert.deepEqual(requested, ['sample', 'sample', 'sample-mov']);
  pending.pop()('6'.repeat(32));
  await reopened;
  pending.shift()('5'.repeat(32));
  await again;
  assert.match(ui.video.src, /6{32}\/file$/);
  ui['#close'].onclick();
  assert.deepEqual(closed, ['4'.repeat(32), '5'.repeat(32), '6'.repeat(32)]);
  const expiring = sample.api.prepare(ui.video, 'sample');
  await tick();
  pending.shift()('7'.repeat(32), 5);
  await assert.rejects(expiring);
  assert.equal(closed.at(-1), '7'.repeat(32), 'unusable grant must be released');

  // 4. A client clock behind the NAS must not let the first context expire mid-play.
  let now = 100000, contexts = 0, csrfExpiry, denied = false, failure;
  const long = makeEnv({
    baseURI: 'https://nas.local/apps/gallery/', prefix,
    fetchImpl: async (url, opts) => {
      if (url.pathname.endsWith('/context')) {
        csrfExpiry = now + 3600;
        contexts++;
        return { ok: true, json: async () => ({ csrf: String(contexts), csrfExpiresAt: csrfExpiry }) };
      }
      const body = JSON.parse(opts.body);
      if (body.close) return { ok: true, json: async () => ({ ok: true }) };
      if (denied || now >= csrfExpiry) return { ok: false, status: 403 };
      assert.equal(opts.headers['X-CSRF-Token'], String(contexts));
      const playId = '8'.repeat(32);
      if (now > 100000) assert.equal(body.playId, playId);
      const ttlSec = Math.min(csrfExpiry - now, 600);
      return { ok: true, json: async () => ({
        playId, src: prefix + '/_hub/media/' + playId + '/file', ttlSec, expiresAt: now + ttlSec,
      }) };
    },
  });
  long.ctx.Date = { now: () => (now - 300) * 1000 };
  const movie = makeVideo();
  await long.api.prepare(movie, 'clip', error => { failure = error; });
  async function advance() {
    const timer = long.timers.find(t => !t.cleared);
    assert.ok(timer, 'playback should still be renewing');
    timer.cleared = true;
    now += timer.ms / 1000;
    timer.fn();
    await tick();
  }
  while (now < 103600 && !failure) await advance();
  assert.equal(failure, undefined);
  assert.equal(contexts, 2);
  assert.match(movie.src, /8{32}\/file$/);
  denied = true;
  await advance();
  assert.equal(failure?.status, 403, 'revoked playback is not a transient error');
  assert.equal(movie.src, '');
  assert.ok(long.timers.every(t => t.cleared));
})();
"""
        template = script_path.parent / "templates/media.js"
        proc = subprocess.run(
            ["node", "-e", harness, str(script_path), str(template)], capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
