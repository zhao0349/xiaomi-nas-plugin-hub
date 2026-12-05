"""Hub operations against the bundled Songloft server and MIoT plugin."""
import base64
import http.client
import ipaddress
import json
import socket
import threading
import time
from urllib.parse import urlencode, urlsplit


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def field(data, key):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ApiError("缺少必要参数 " + key)
    return value.strip()


def number(data, key, default=None):
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ApiError("无效的数字参数 " + key)
    try:
        return int(value)
    except ValueError:
        raise ApiError("无效的数字参数 " + key) from None


def song_fields(row):
    return {key: row.get(key) for key in ("id", "title", "artist")}


def server_url(value, port):
    # MIoT includes a media token in speaker URLs. Only point it at this NAS.
    try:
        parsed = urlsplit(value)
        address = ipaddress.IPv4Address(parsed.hostname)
        if (parsed.scheme != "http" or parsed.port != port or parsed.username is not None
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or address.is_loopback or address.is_unspecified or address.is_multicast):
            raise ValueError
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((str(address), 0))
        return f"http://{address}:{port}"
    except (ValueError, OSError):
        raise ApiError(f"请选择或输入本机的局域网 IPv4 地址，端口为 {port}") from None


def qr_image(url):
    # Request only Xiaomi's own image. Deliberately do not follow redirects.
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname
            or not parsed.hostname.endswith(".xiaomi.com") or parsed.port not in (None, 443)):
        return ""
    connection = http.client.HTTPSConnection(parsed.hostname, timeout=5)
    try:
        connection.request("GET", parsed.path + ("?" + parsed.query if parsed.query else ""))
        response = connection.getresponse()
        mime = response.getheader("Content-Type", "").split(";")[0].lower()
        if response.status == 200 and mime in ("image/png", "image/jpeg", "image/gif"):
            image = response.read(256 * 1024 + 1)
            if 0 < len(image) <= 256 * 1024:
                return f"data:{mime};base64," + base64.b64encode(image).decode("ascii")
    except (http.client.HTTPException, OSError):
        pass  # The caller can still open or encode loginUrl.
    finally:
        connection.close()
    return ""


class Songloft:
    def __init__(self, engine, sandbox):
        from local_music import LocalMusic

        self.engine = engine
        self.sandbox = sandbox
        self.port = urlsplit(engine.base_url).port
        self.token = ""
        self.login_lock = threading.Lock()
        self.settings_lock = threading.Lock()
        self.local = LocalMusic(self)

    def _request(self, method, path, data, token, image=False):
        if not self.engine.state()["running"]:
            raise ApiError("请先启动 Songloft 引擎", 503)
        headers = {"Accept": "image/*" if image else "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        body = None
        if data is not None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=40)
        try:
            conn.request(method, "/api/v1" + path, body, headers)
            resp = conn.getresponse()
            if resp.status >= 400:
                raise ApiError(f"Songloft 请求失败（HTTP {resp.status}）", resp.status)
            if image:
                mime = resp.headers.get_content_type()
                if mime not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
                    raise ApiError("歌曲没有可显示的本地封面", 404)
                cover = resp.read(4 * 1024 * 1024 + 1)
                if len(cover) > 4 * 1024 * 1024:
                    raise ApiError("歌曲封面超过缩略图大小限制", 413)
                return mime, cover
            return json.load(resp)
        except (OSError, http.client.HTTPException, ValueError):
            raise ApiError("无法取得 Songloft 响应，请检查引擎状态后重试", 503) from None
        finally:
            conn.close()

    def _login(self, expired):
        with self.login_lock:
            if self.token == expired:
                session = self._request("POST", "/auth/login", {
                    "username": "admin", "password": self.engine.login_password,
                }, "")
                self.token = session["access_token"]
            return self.token

    def call(self, path, *, method="GET", data=None, image=False):
        token = self.token or self._login("")
        try:
            return self._request(method, path, data, token, image)
        except ApiError as exc:
            if exc.status != 401:
                raise
        return self._request(method, path, data, self._login(token), image)

    def cover(self, query):
        song_id = number(query, "songId")
        if not 0 < song_id <= 2**63 - 1:
            raise ApiError("无效的歌曲 ID")
        return self.call(f"/songs/{song_id}/cover?local_only=1&w=192", image=True)

    def miot(self, path, data=None):
        result = self.call("/jsplugin/miot" + path, method="POST" if data is not None else "GET", data=data)
        if result.get("success") is not True:
            # Upstream errors can include URLs and account parameters.
            if path.startswith("/auth/"):
                raise ApiError("小米账号请求失败，请检查 NAS 的网络连接或重新扫码", 502)
            if path.startswith(("/player/", "/mina/")):
                raise ApiError("小爱音箱请求失败，请检查账号、设备在线状态和局域网地址", 502)
            raise ApiError("MIoT 插件未能完成请求，请确认引擎已启动后重试", 502)
        return result

    def state(self, *, local=False):
        engine = self.engine.state()
        view = {"running": engine["running"], "engineError": engine.get("error", ""),
                "libraryPath": "", "serverUrl": "", "suggestedUrls": [], "scan": {}}
        if engine["running"]:
            try:
                path = self.call("/settings/music-path")["path"]
                if path.startswith(self.sandbox.default_logical_root + "/") or path == self.sandbox.default_logical_root:
                    view["libraryPath"] = path
                scan = self.call("/scan/progress")
                view["scan"] = {key: scan.get(key) for key in ("status", "scanned_files", "total_files", "local_song_count", "failed_files")}
                if not local:
                    config = self.miot("/config")["data"]
                    view.update(serverUrl=config["server_host"], suggestedUrls=config["suggested_addresses"])
            except ApiError as exc:
                view["engineError"] = str(exc)
        return view

    def scan(self, path):
        self.sandbox.require_existing_host_dir(path)
        # The scanner updates asynchronously after music-path was saved.
        # Validate against its actual active root before starting a full scan.
        for _ in range(10):
            if self.call("/scan/directories")["root"] == path:
                break
            time.sleep(0.1)
        else:
            raise ApiError("曲库目录正在切换，请稍后重新扫描", 409)
        self.call("/scan", method="POST", data={})
        return {}

    def settings(self, data, *, local=False):
        logical, _ = self.sandbox.require_existing_host_dir(field(data, "libraryPath"))
        with self.settings_lock:
            current = self.call("/settings/music-path")
            if not local:
                self.miot("/config", {"server_host": server_url(field(data, "serverUrl"), self.port)})
            if current["path"] != logical:
                current["path"] = logical
                self.call("/settings/music-path", method="PUT", data=current)
                self.scan(logical)
        return {}

    def get(self, path, query):
        if path == "/api/local/state":
            return self.state(local=True)
        if path.startswith("/api/local/"):
            return self.local.get(path[len("/api/local/"):], query)
        if path == "/api/state":
            return self.state()
        if path == "/api/storage/dirs":
            self.sandbox.ensure_pool_ready()
            return {"directories": self.sandbox.list_directories(query.get("parent", ""))}
        if path == "/api/accounts":
            rows = self.miot("/auth/status")["data"]
            return {"accounts": [{"id": r["id"], "name": r.get("account_name") or r["id"],
                                  "loggedIn": bool(r.get("logged_in") and r.get("is_valid"))} for r in rows]}
        if path == "/api/devices":
            groups = self.miot("/mina/devices")["data"]
            return {"devices": [{"id": d["deviceID"], "name": d.get("alias") or d.get("name") or d["deviceID"],
                                 "accountId": group["account_id"]}
                                for group in groups for d in group.get("devices") or []]}
        if path == "/api/playlists":
            rows = self.miot("/playlists")["data"]
            return {"playlists": [{"id": r["id"], "name": r["name"], "count": r.get("song_count", 0)} for r in rows]}
        if path == "/api/songs":
            playlist = number(query, "playlistId")
            page = urlencode({"limit": 50, "offset": max(0, number(query, "offset", 0)), "keyword": query.get("q", "")})
            rows = self.miot(f"/playlists/{playlist}/songs?{page}")["data"]
            return {"songs": [song_fields(s) for s in rows["songs"]], "total": rows["total"]}
        if path == "/api/player":
            device = {"account_id": field(query, "accountId"), "device_id": field(query, "deviceId")}
            state = self.miot("/player/status?" + urlencode(device))["data"]
            song = state.get("current_song")
            return {"state": state["state"], "song": song_fields(song) if song else None,
                    "playlistName": state.get("playlist_name", "")}
        raise ApiError("接口不存在", 404)

    def post(self, path, data):
        if path == "/api/local/settings":
            return self.settings(data, local=True)
        if path.startswith("/api/local/"):
            return self.local.post(path[len("/api/local/"):], data)
        if path == "/api/settings":
            return self.settings(data)
        if path == "/api/scan":
            with self.settings_lock:
                return self.scan(self.call("/settings/music-path")["path"])
        if path in ("/api/engine/start", "/api/engine/stop"):
            if path.endswith("/start"):
                self.engine.start()
            else:
                self.local.close()
                self.engine.stop()
            return {}
        if path == "/api/auth/qrcode":
            result = self.miot("/auth/qrcode", {})
            return {"accountId": result["account_id"], "qrUrl": qr_image(result.get("qrcode_url", "")),
                    "loginUrl": result.get("login_url", "")}
        if path == "/api/auth/poll":
            result = self.miot("/auth/qrcode/poll", {"account_id": field(data, "accountId")})
            return {"state": result["state"], "message": result.get("message", "")}
        if path in ("/api/player/play", "/api/player/toggle", "/api/player/next"):
            command = {"account_id": field(data, "accountId"), "device_id": field(data, "deviceId")}
            if path.endswith("/play"):
                self.sandbox.require_existing_host_dir(self.call("/settings/music-path")["path"])
                command.update(playlist_id=number(data, "playlistId"), play_mode="order")
                if data.get("songId") is not None:
                    command["song_id"] = number(data, "songId")
            self.miot(path[len("/api"):], command)
            return {}
        raise ApiError("接口不存在", 404)
