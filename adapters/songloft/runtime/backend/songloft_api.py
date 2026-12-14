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
    def __init__(self, message, status=400, *, code=None, extra=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.extra = dict(extra) if extra else {}


def other_mode_conflict(other):
    label = "小米云" if other["mode"] == "cloud" else "DLNA"
    raise ApiError(
        f"该音箱当前正通过{label}播放，确认后将切换并接管播放",
        409,
        code="OTHER_MODE_PLAYING",
        extra={"otherPlayback": other},
    )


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


def play_mode(data):
    mode = field(data, "mode")
    if mode not in ("order", "random", "single", "loop"):
        raise ApiError("无效的播放模式")
    return mode


def seek_position(data):
    position = number(data, "position")
    if position < 0:
        raise ApiError("播放进度必须为非负秒数")
    return position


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
        from library import Library

        self.engine = engine
        self.sandbox = sandbox
        self.port = urlsplit(engine.base_url).port
        self.token = ""
        self.login_lock = threading.Lock()
        self.settings_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active_cloud_targets = {}
        self._scan_maybe_active = False
        self.library = Library(self)
        self.local = LocalMusic(self)

    def _request(self, method, path, data, token, image=False, *, timeout=40):
        if not self.engine.state()["running"]:
            raise ApiError("请先启动 Songloft 引擎", 503)
        headers = {"Accept": "image/*" if image else "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        body = None
        if data is not None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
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

    def _login(self, expired, *, timeout=40):
        with self.login_lock:
            if self.token == expired:
                session = self._request("POST", "/auth/login", {
                    "username": "admin", "password": self.engine.login_password,
                }, "", timeout=timeout)
                self.token = session["access_token"]
            return self.token

    def call(self, path, *, method="GET", data=None, image=False, timeout=40):
        token = self.token or self._login("", timeout=timeout)
        try:
            return self._request(method, path, data, token, image, timeout=timeout)
        except ApiError as exc:
            if exc.status != 401:
                raise
        return self._request(method, path, data, self._login(token, timeout=timeout), image, timeout=timeout)

    def _set_cloud_playing(self, account_id, device_id, playing):
        key = (account_id, device_id)
        with self._state_lock:
            if playing:
                self._active_cloud_targets[key] = time.monotonic()
            else:
                self._active_cloud_targets.pop(key, None)

    def update_readiness(self):
        with self.local.players_lock:
            players = list(self.local.players.values())
        for player in players:
            if player.snapshot().get("state") == "playing":
                return True, "正在使用局域网音箱播放音乐"
        if not self.engine.state().get("running"):
            with self._state_lock:
                self._active_cloud_targets.clear()
                self._scan_maybe_active = False
            return False, ""
        with self._state_lock:
            cloud_targets = list(self._active_cloud_targets)
            scan_active = self._scan_maybe_active
        for account_id, device_id in cloud_targets:
            try:
                res = self.call(
                    "/jsplugin/miot/player/status?" + urlencode({"account_id": account_id, "device_id": device_id}),
                    timeout=0.8,
                )
            except ApiError:
                continue
            if res.get("success") is True:
                if (res.get("data") or {}).get("state") == "playing":
                    return True, "小爱音箱正在播放音乐"
                self._set_cloud_playing(account_id, device_id, False)
        if scan_active or self.library.pending_scan:
            try:
                progress = self.call("/scan/progress", timeout=0.8)
            except ApiError:
                progress = {}
            if self.library.pending_scan or progress.get("status") in {
                "scanning", "importing", "splitting_cue", "creating_playlists", "cancelling",
            }:
                return True, "正在扫描音乐库"
            with self._state_lock:
                self._scan_maybe_active = False
        return False, ""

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

    def _cloud_renderer_mac(self, device):
        try:
            return self.miot("/player/renderer", {
                "account_id": device["account_id"],
                "device_id": device["device_id"],
            }).get("data") or ""
        except ApiError:
            return ""

    def cloud_settings(self):
        config = self.miot("/config")["data"]
        return {"serverUrl": config["server_host"], "suggestedUrls": config["suggested_addresses"]}

    def state(self, *, local=False):
        engine = self.engine.state()
        view = {"running": engine["running"], "engineError": engine.get("error", ""),
                "libraryPath": "", "serverUrl": "", "suggestedUrls": [], "scan": {}}
        if engine["running"]:
            try:
                sources = self.library.sources()["sources"]
                view["libraryPath"] = sources[0] if sources else ""
                scan = self.library.get("/api/library/scan/progress", {})
                view["scan"] = {key: scan.get(key) for key in ("status", "scanned_files", "total_files", "local_song_count", "failed_files")}
                if not local:
                    view.update(self.cloud_settings())
            except ApiError as exc:
                view["engineError"] = str(exc)
        return view

    def settings(self, data, *, local=False):
        logical = None
        if local or "libraryPath" in data:
            logical, _ = self.sandbox.require_existing_host_dir(field(data, "libraryPath"))
        with self.settings_lock:
            if not local:
                self.miot("/config", {"server_host": server_url(field(data, "serverUrl"), self.port)})
            if logical:
                settings = self.library.sources()
                sources = settings["sources"]
                if not sources or sources[0] != logical:
                    self.library.post("/api/library/sources", {
                        "sources": [logical, *(p for p in sources[1:] if p != logical)],
                        "includeVideo": settings["includeVideo"],
                    })
        return {}

    def get(self, path, query):
        if path.startswith("/api/library/"):
            return self.library.get(path, query)
        if path == "/api/local/state":
            return self.state(local=True)
        if path.startswith("/api/local/"):
            return self.local.get(path[len("/api/local/"):], query)
        if path == "/api/state":
            return self.state()
        if path == "/api/cloud/settings":
            return self.cloud_settings()
        if path == "/api/storage/dirs":
            self.sandbox.ensure_pool_ready()
            return {
                "root": getattr(self.sandbox, "default_logical_root", ""),
                "directories": self.sandbox.list_directories(query.get("parent", "")),
            }
        if path == "/api/accounts":
            rows = self.miot("/auth/status")["data"]
            return {"accounts": [{"id": r["id"], "name": r.get("account_name") or r["id"],
                                  "loggedIn": bool(r.get("logged_in") and r.get("is_valid"))} for r in rows]}
        if path == "/api/devices":
            groups = self.miot("/mina/devices")["data"]
            return {"devices": [{"id": d["deviceID"], "name": d.get("alias") or d.get("name") or d["deviceID"],
                                 "accountId": group["account_id"]}
                                for group in groups for d in group.get("devices") or []]}
        if path in ("/api/playlists", "/api/songs"):
            return self.library.get("/api/library/" + path.rsplit("/", 1)[-1], query)
        if path == "/api/player":
            device = {"account_id": field(query, "accountId"), "device_id": field(query, "deviceId")}
            state = self.miot("/player/status?" + urlencode(device))["data"]
            song = state.get("current_song")
            sample = state.get("measurement")
            seek_pending = bool(song and state["state"] == "paused" and state.get("seekPending"))
            confirmed = bool(not seek_pending and song and sample and sample["songId"] == song["id"])
            position = sample["position"] if confirmed else state.get("position")
            view_state = sample["state"] if confirmed else state["state"]
            self._set_cloud_playing(device["account_id"], device["device_id"], view_state == "playing")
            other = None
            if view_state != "playing":
                mac = self._cloud_renderer_mac(device)
                if mac:
                    other = self.local.active_for_mac(mac)
            return {"state": view_state, "song": song_fields(song) if song else None,
                    "playlistId": state.get("playlist_id"), "mode": state.get("play_mode") or "order",
                    "position": max(0, int(position or 0)), "duration": max(0, int(state.get("duration") or 0)),
                    "positionConfirmed": confirmed, "seekPending": seek_pending,
                    "positionEstimated": bool(not confirmed and song and state.get("positionEstimated")),
                    "seekTransport": state.get("seekTransport", "cloud"),
                    "positionSampledAtMs": sample["sampledAt"] if confirmed else None,
                    "positionSampleAgeMs": max(0, time.time_ns() // 1000000 - sample["sampledAt"]) if confirmed else None,
                    "playlistName": state.get("playlist_name", ""),
                    "otherPlayback": other}
        raise ApiError("接口不存在", 404)

    def post(self, path, data):
        if path.startswith("/api/library/"):
            res = self.library.post(path, data)
            if path in ("/api/library/scan", "/api/library/sources"):
                with self._state_lock:
                    self._scan_maybe_active = True
            return res
        if path == "/api/local/settings":
            return self.settings(data, local=True)
        if path.startswith("/api/local/"):
            return self.local.post(path[len("/api/local/"):], data)
        if path == "/api/settings":
            return self.settings(data)
        if path == "/api/storage/dirs":
            self.sandbox.ensure_pool_ready()
            parent = data.get("parent")
            name = data.get("name")
            if not isinstance(parent, str) or not parent.strip() or not isinstance(name, str):
                raise ApiError("需要父目录和目录名", 400)
            created = self.sandbox.create_subdirectory(parent, name)
            return {
                "path": created,
                "directories": self.sandbox.list_directories(parent),
            }
        if path == "/api/scan":
            with self.settings_lock:
                res = self.library.post("/api/library/scan", {})
            with self._state_lock:
                self._scan_maybe_active = True
            return res
        if path in ("/api/engine/start", "/api/engine/stop"):
            if path.endswith("/start"):
                self.engine.start()
            else:
                self.local.close()
                self.engine.stop()
                with self._state_lock:
                    self._active_cloud_targets.clear()
                    self._scan_maybe_active = False
            return {}
        if path == "/api/auth/qrcode":
            result = self.miot("/auth/qrcode", {})
            return {"accountId": result["account_id"], "qrUrl": qr_image(result.get("qrcode_url", "")),
                    "loginUrl": result.get("login_url", "")}
        if path == "/api/auth/poll":
            result = self.miot("/auth/qrcode/poll", {"account_id": field(data, "accountId")})
            return {"state": result["state"], "message": result.get("message", "")}
        if path in ("/api/player/play", "/api/player/toggle", "/api/player/previous", "/api/player/next",
                    "/api/player/seek", "/api/player/mode"):
            command = {"account_id": field(data, "accountId"), "device_id": field(data, "deviceId")}
            confirm = data.get("confirmTakeover") is True
            takes_over = False
            if path.endswith("/play"):
                selected = number(data, "songId") if data.get("songId") is not None else None
                command["playlist_id"] = self.library.playlist_id(number(data, "playlistId"), selected)
                if "mode" in data:
                    command["play_mode"] = play_mode(data)
                if selected is not None:
                    command["song_id"] = selected
                takes_over = True
            elif path.endswith("/mode"):
                command["play_mode"] = play_mode(data)
            elif path.endswith("/seek"):
                command["position"] = seek_position(data)
                status = self.miot("/player/status?" + urlencode(command))["data"]
                takes_over = status.get("state") == "playing"
            elif path.endswith("/toggle"):
                status = self.miot("/player/status?" + urlencode(command))["data"]
                takes_over = status.get("state") != "playing"
            elif path.endswith(("/next", "/previous")):
                takes_over = True
                status = self.miot("/player/status?" + urlencode(command))["data"]
                if status.get("play_mode") == "single" and status.get("current_song"):
                    # Upstream repeats on manual skip in single mode. Keep repeat
                    # for natural ends and explicitly select the requested neighbour.
                    playlist = status["playlist_id"]
                    _, tracks = self.library.playback(playlist)
                    if not tracks:
                        raise ApiError("该歌单没有可播放的歌曲", 409)
                    selected = status["current_song"]["id"]
                    index = next((i for i, song in enumerate(tracks) if song["id"] == selected), None)
                    if index is None:
                        raise ApiError("当前歌曲已从歌单移除，请重新选择", 409)
                    direction = 1 if path.endswith("/next") else -1
                    command.update(playlist_id=playlist, play_mode="single", song_id=tracks[(index + direction) % len(tracks)]["id"])
                    path = "/api/player/play"
            if takes_over:
                mac = self._cloud_renderer_mac(command)
                with self.local.start_lock(mac):
                    if mac and not confirm:
                        other = self.local.active_for_mac(mac)
                        if other:
                            other_mode_conflict(other)
                    result = self.miot(path[len("/api"):], command)
                    if path.endswith("/seek") and result.get("seekPending") is True:
                        self._set_cloud_playing(command["account_id"], command["device_id"], True)
                        return {"seekPending": True, "position": result["position"]}
                    if path.endswith("/toggle") and (result.get("data") or {}).get("state") == "paused":
                        self._set_cloud_playing(command["account_id"], command["device_id"], False)
                        return {}
                    self._set_cloud_playing(command["account_id"], command["device_id"], True)
                    self.local.release_to_cloud(mac)
                return {}
            result = self.miot(path[len("/api"):], command)
            if path.endswith("/toggle") and (result.get("data") or {}).get("state") == "paused":
                self._set_cloud_playing(command["account_id"], command["device_id"], False)
            if path.endswith("/seek") and result.get("seekPending") is True:
                return {"seekPending": True, "position": result["position"]}
            return {}
        raise ApiError("接口不存在", 404)
