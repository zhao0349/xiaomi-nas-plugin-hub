"""Owner-authorized, local MP4/MOV playback for signed SDK extensions."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from html import escape
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time

from . import native_entry
from .installer import HubError
from .media_file import send_file_range
from .media_reader import OwnerReader, parts
from .security import (
    SecurityBoundaryError, atomic_write_private_json, extract_cookie_value, read_private_json,
)

TTL = 600
CSRF_TTL = 3600
PLAY_ID = r"[a-f0-9]{32}"
PLUGIN_ID = r"[a-z0-9][a-z0-9-]{2,39}"
DENIED = (OSError, ValueError, TypeError, KeyError, SecurityBoundaryError, HubError,
          http.client.HTTPException, RecursionError)


def require(ok):
    if not ok:
        raise PermissionError


def _media_cookie(scope: Scope, path: str, value: str, max_age: int) -> str:
    policy = "SameSite=Strict" if scope.lan else "SameSite=None; Partitioned"
    return f"xmhub_media={value}; Path={path}; HttpOnly; Secure; Max-Age={max_age}; {policy}"


@dataclass(frozen=True)
class Scope:
    plugin: str
    prefix: str
    owner: str
    installation: str
    pin: str | None
    parent: str
    lan: bool


@dataclass
class Playback:
    scope: Scope
    csrf: str
    asset: str
    cookie: str
    identity: tuple
    expires: int


def _scope(h, prefix, plugin, pin_key):
    server = h.hub_server
    installer = server.installer
    lan = h._is_lan_panel()
    owner = server.user_id
    require(not server.health_only and h._is_matching_route_user())
    require(len(h.headers.get_all("Cookie", [])) <= 1)
    if lan:
        session = h._verify_session()
        require(session and session["channel"] == "lan_direct" and not h._has_conflicting_client_identity())
        parent = hashlib.sha256(session["token"].encode()).hexdigest()
    else:
        require(server.is_unix_socket)
        parent = server.extension_media.epoch + str(server.lan_auth.session_epoch)
    if pin_key:
        index = read_private_json(installer.state_dir.parent / "native-projections.json")
        plugin = index[pin_key]["info"]["ext"]["packageId"]
    require(isinstance(plugin, str) and re.fullmatch(PLUGIN_ID, plugin))
    state = read_private_json(installer.state_dir / (plugin + ".json"))
    manifest = state["manifest"]
    require(state["managed"] is True and state["userId"] == owner
            and state["signatureStatus"] in ("official", "thirdParty")
            and manifest["id"] == plugin and manifest["media"] == "media.file.v1"
            and manifest["entry"] == {"type": "unix-http"} and state["mediaInstallId"])
    pin = None
    if pin_key:
        require(state.get("nativeProjected") is True
                and native_entry.plugin_projection_key(plugin, manifest) == pin_key)
        pin = state.get("mediaPinId", "")
    return Scope(plugin, prefix, owner, state["mediaInstallId"], pin, parent, lan)


def route(h):
    srv = h.hub_server
    base = rf"/plugin/u?{re.escape(srv.uid_num)}/pluginhub"
    if h._is_lan_panel():
        prefix = rf"(?:{base})?/apps/(?P<plugin>{PLUGIN_ID})"
        path = h.path.partition("?")[0]
    else:
        require(srv.is_unix_socket and h.path in ("/__xmhub_sdk_control", "/__xmhub_sdk_file"))
        if h.path == "/__xmhub_sdk_control":
            require(h._is_trusted_client() and h._has_valid_cgi_proxy_token()
                    and h.headers.get("X-Xiaomi-Authenticated-User") == srv.user_id)
        prefix = rf"(?:{base}/apps/(?P<plugin>{PLUGIN_ID})|/plugin/u?{re.escape(srv.uid_num)}/(?P<pin>xmhubapp[0-9]+))"
        path = h.headers.get("X-Xmhub-Media-Path", "")
    match = re.fullmatch(rf"({prefix})/_hub/media/(context|session|access|{PLAY_ID}/file)", path)
    require(match)
    action = match.groups()[-1]
    if not h._is_lan_panel():
        require(action != "access" and (h.path == "/__xmhub_sdk_file") == action.endswith("/file"))
    scope = _scope(h, match[1], match["plugin"], match.groupdict().get("pin"))
    return scope, action


def resolve(h, scope, asset):
    """Use only the installed extension's authenticated, private SDK callback."""
    require(isinstance(asset, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", asset))
    srv = h.hub_server
    installer = srv.installer
    manifest, token, error = native_entry._load_bridged_app_runtime(
        scope.plugin, scope.owner, installer.state_dir, {}, proxy_token=srv.cgi_proxy_token,
        nas_root=installer.root, lan_market_prefix="" if scope.lan else None,
        require_projected=scope.pin is not None,
    )
    require(not error and token and manifest and manifest.get("media") == "media.file.v1")
    sock = installer.root / native_entry.plugin_socket_path(scope.plugin, manifest).lstrip("/")
    conn = native_entry.UnixConnection("localhost", socket_path=str(sock), timeout=3)
    header = "X-Xiaomi-LAN-Proxy-Token" if scope.lan else "X-Xiaomi-Proxy-Token"
    try:
        conn.request("POST", "/_xmhub/resolve", asset.encode("ascii"),
                     {header: token, "X-Xiaomi-Authenticated-User": scope.owner})
        result = conn.getresponse()
        require(result.status == 200)
        raw = result.read(4097)
        require(len(raw) <= 4096)
        value = json.loads(raw)
    finally:
        conn.close()
    relative, version = value["path"], value["version"]
    parts(relative)
    require(isinstance(version, str) and 0 < len(version) <= 128)
    mime = {".mp4": "video/mp4", ".mov": "video/quicktime"}.get(Path(relative).suffix.lower())
    require(mime)
    return relative, version, mime


def _file_key(stream):
    st = os.fstat(stream.fileno())
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _access_path(h, scope):
    return h.hub_server.installer.security_state_dir / ("media-" + scope.plugin + ".json")


def _pool(h):
    return h.hub_server.pool_mount or h.hub_server.installer.root / "nas/pool0"


def _access(h, scope, reader):
    # Only the independent, logged-in Hub panel can approve a directory.
    require(scope.lan)
    session = h._require_auth(mutate=h.command == "POST")
    if not session:
        return
    location = _access_path(h, scope)
    if h.command == "POST":
        body = h._read_strict_json_dict(allowed_keys={"root"}, reject_duplicates=True)
        root = body["root"]
        if root == "":
            record = {}
        else:
            key, fd = reader.open(_pool(h), scope.owner, root)
            os.close(fd)
            record = dict(root=root, key=key, owner=scope.owner, install=scope.installation,
                          generation=secrets.token_hex(16))
        atomic_write_private_json(location, record)
        h._send_json(200, {"ok": True})
        return
    require(h.command == "GET")
    nonce = secrets.token_hex(16)
    record = read_private_json(location, {})
    active = record.get("install") == scope.installation and record.get("owner") == scope.owner
    current = escape(record["root"]) if active else "未授权"
    state = read_private_json(h.hub_server.installer.state_dir / (scope.plugin + ".json"), {})
    raw_name = state.get("manifest", {}).get("name") if isinstance(state, dict) else None
    display_name = escape(str(raw_name)) if raw_name else escape(scope.plugin)
    plugin_id = escape(scope.plugin)
    revoke_disabled = "" if active else " disabled"
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>原片读取授权 - {display_name}</title>
<style nonce="{nonce}">
:root{{color-scheme:light dark;font:100%/1.6 system-ui,-apple-system,sans-serif}}
body{{margin:0;padding:1.5rem 1rem}}
main{{max-width:34rem;margin:2rem auto}}
h2{{margin:0 0 .75rem;font-size:1.25rem}}
p{{margin:.5rem 0}}
.row{{display:flex;gap:.5rem;margin:1rem 0;flex-wrap:wrap}}
input{{flex:1 1 14rem;padding:.5rem .65rem;font:inherit}}
button{{padding:.5rem .9rem;font:inherit;cursor:pointer}}
button:disabled{{opacity:.5;cursor:not-allowed}}
#message{{min-height:1.4em;font-size:.95rem}}
</style>
<main><h2>{display_name}（{plugin_id}）的原片读取权限</h2>
<p>当前授权目录为 <strong>{current}</strong>，仅允许该插件读取所选目录及其子目录中的 MP4、MOV 原片。</p>
<p>请填写机主 data 目录下已有的相对目录，例如 <code>我的照片</code> 或 <code>Movies/Family</code>。重新授权或撤销后，旧播放地址会立即失效。</p>
<div class="row"><input id="folder" aria-label="媒体目录" placeholder="例如：我的照片 或 Movies/Family" required>
<button id="grant" type="button">授权此目录</button>
<button id="revoke" type="button"{revoke_disabled}>撤销授权</button></div>
<p role="status" id="message"></p></main>
<script nonce="{nonce}">
async function save(root) {{
  const msg = document.querySelector('#message');
  try {{
    const r = await fetch(location.pathname, {{method:'POST', credentials:'include',
      headers:{{'Content-Type':'application/json','X-CSRF-Token':'{session["csrf"]}'}},
      body:JSON.stringify({{root}})}});
    if (!r.ok) throw Error();
    location.reload();
  }} catch {{ msg.textContent='保存失败，请检查登录状态、目录权限和数据池挂载。'; }}
}}
document.querySelector('#grant').onclick=()=>{{
  const input=document.querySelector('#folder');
  input.value=input.value.trim().replace(/\\/+$/,'');
  if(input.reportValidity()) save(input.value);
}};
document.querySelector('#revoke').onclick=()=>save('');
</script></html>"""
    h._send_bytes(
        200,
        page.encode("utf-8"),
        "text/html; charset=utf-8",
        csp=(
            f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
            "connect-src 'self'; frame-ancestors 'none'"
        ),
    )


class ExtensionMedia:
    def __init__(self, *, slot_timeout: float = 0.5):
        self.reader = OwnerReader()
        self.lock = threading.Lock()
        self.control_slots = threading.BoundedSemaphore(8)
        self.stream_slots = threading.BoundedSemaphore(8)
        self.slot_timeout = max(0.0, float(slot_timeout))
        self.plays: dict[str, Playback] = {}
        self.epoch = secrets.token_hex(16)

    def logout(self):
        with self.lock:
            self.epoch = secrets.token_hex(16)
            self.plays.clear()

    def open_asset(self, h, scope, asset):
        auth = read_private_json(_access_path(h, scope))
        require(auth["owner"] == scope.owner and auth["install"] == scope.installation)
        path, version, mime = resolve(h, scope, asset)
        key, fd = self.reader.open(_pool(h), scope.owner, auth["root"], path)
        stream = os.fdopen(fd, "rb")
        try:
            require(key == auth["key"] and scope == route(h)[0])
            require(auth == read_private_json(_access_path(h, scope)))
            return stream, (auth["generation"], path, version, _file_key(stream)), mime
        except Exception:
            stream.close()
            raise

    def control(self, h, scope, action):
        # The page secret is scoped to the exact entry and signed-in parent.
        def sign(value):
            return h._sign_text("media:" + repr(scope) + ":" + value)

        now = int(time.time())
        if action == "context":
            require(h.command == "GET")
            csrf_expires = now + CSRF_TTL
            value = str(csrf_expires) + "." + secrets.token_hex(16)
            h._send_json(200, {"csrf": value + "." + sign(value), "lan": scope.lan, "csrfExpiresAt": csrf_expires})
            return
        require(action == "session" and h.command == "POST" and h._check_same_origin_headers())
        csrf = h.headers.get("X-CSRF-Token", "")
        require(len(h.headers.get_all("X-CSRF-Token", [])) == 1 and csrf.isascii() and len(csrf) < 128)
        value, sig = csrf.rsplit(".", 1)
        require(secrets.compare_digest(sig, sign(value)))
        expires = min(int(value.split(".")[0]), now + TTL)
        if scope.lan:
            parent = h._verify_session()
            require(parent)
            expires = min(expires, parent["expires"])
        require(expires > now)
        body = h._read_strict_json_dict(max_bytes=1024, reject_duplicates=True,
                                        allowed_keys={"assetId", "playId", "close"})
        close_flag = body.get("close")
        require(close_flag in (None, True))
        pid = body.get("playId")
        if close_flag is True:
            require(isinstance(pid, str) and re.fullmatch(PLAY_ID, pid))
            with self.lock:
                old = self.plays[pid]
                require(old.scope == scope)
                del self.plays[pid]
            path = f"{scope.prefix}/_hub/media/{pid}/file"
            h._send_json(200, {"ok": True}, {"Set-Cookie": _media_cookie(scope, path, "", 0)})
            return
        if pid is not None:
            require(isinstance(pid, str) and re.fullmatch(PLAY_ID, pid))
            with self.lock:
                old = self.plays[pid]
                require(old.scope == scope and old.expires > now and old.asset == body["assetId"])
        asset = body["assetId"]
        stream, identity, _ = self.open_asset(h, scope, asset)
        stream.close()
        with self.lock:
            now = int(time.time())
            require(expires > now)
            self.plays = {k: v for k, v in self.plays.items() if v.expires > now}
            if pid is None:
                require(len(self.plays) < 128)
                pid = secrets.token_hex(16)
                play = Playback(scope, csrf, asset, secrets.token_urlsafe(32), identity, expires)
                self.plays[pid] = play
            else:
                require(self.plays.get(pid) is old and old.identity == identity)
                old.expires = expires
                old.csrf = csrf
                play = old
        path = f"{scope.prefix}/_hub/media/{pid}/file"
        cookie = _media_cookie(scope, path, play.cookie, expires - now)
        h._send_json(200, {"src": path, "playId": pid, "ttlSec": expires - now, "expiresAt": expires},
                     {"Set-Cookie": cookie})

    def send(self, h, scope, pid):
        require(h.command in ("GET", "HEAD") and "Transfer-Encoding" not in h.headers
                and h.headers.get("Content-Length", "0") == "0")
        cookie = extract_cookie_value(h.headers.get("Cookie"), "xmhub_media") or ""
        with self.lock:
            play = self.plays[pid]
            require(play.scope == scope and play.expires > time.time() and cookie.isascii()
                    and secrets.compare_digest(play.cookie, cookie))
        require(len(h.headers.get_all("Range", [])) <= 1)
        value = h.headers.get("Range", "").strip().lower()
        if h.command != "GET" or "If-Range" in h.headers or not value.startswith("bytes=") or "," in value:
            value = None
        stream, identity, mime = self.open_asset(h, scope, play.asset)
        with stream:
            require(identity == play.identity)
            due = time.monotonic() + 2

            def allowed():
                nonlocal due
                with self.lock:
                    if self.plays.get(pid) is not play or play.expires <= time.time():
                        return False
                if time.monotonic() >= due:
                    check, current, _ = self.open_asset(h, scope, play.asset)
                    check.close()
                    if current != identity:
                        return False
                    due = time.monotonic() + 2
                return True

            require(allowed())
            try:
                send_file_range(h, stream, mime, "inline", value, allowed=allowed)
            except DENIED:
                # A response already started. Never append a JSON error to media.
                h.close_connection = True

    def handle(self, h):
        h.close_connection = True
        try:
            scope, action = route(h)
            if action == "access":
                _access(h, scope, self.reader)
            elif action == "context":
                self.control(h, scope, action)
            elif action.endswith("/file"):
                if not self.stream_slots.acquire(timeout=self.slot_timeout):
                    h._send_json(503, {"errorCode": "MEDIA_BUSY"}, {"Retry-After": "1"})
                    return
                try:
                    self.send(h, scope, action.split("/")[0])
                finally:
                    self.stream_slots.release()
            else:
                if not self.control_slots.acquire(timeout=self.slot_timeout):
                    h._send_json(503, {"errorCode": "MEDIA_BUSY"}, {"Retry-After": "1"})
                    return
                try:
                    self.control(h, scope, action)
                finally:
                    self.control_slots.release()
        except DENIED:
            h._send_json(403, {"errorCode": "MEDIA_FORBIDDEN"}, _skip_error_log=True)
