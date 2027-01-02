"""Hub operations against the bundled Songloft server and MIoT plugin."""
import base64
import http.client
import ipaddress
import json
import re
import socket
import threading
import time
from urllib.parse import urlencode, urlsplit

from shared.plugin_families.xiaomi_account import (
    PasswordLoginManager,
    QrLoginManager,
    XiaomiAuthError,
    default_http_request,
    mask_user_id,
    parse_curl_or_manual_credentials,
)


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


QR_MESSAGES = {
    "QR_INIT": "小米未返回有效的扫码参数，请重新获取二维码。",
    "QR_IMAGE": "无法获取有效的二维码，请重新绑定。",
    "QR_NETWORK": "连接小米登录服务失败，请检查 NAS 网络后重试。",
    "QR_HTTP_401": "小米账号服务拒绝了本次授权（HTTP 401），请重新扫码。",
    "QR_HTTP_403": "小米账号服务拒绝了本次授权（HTTP 403），请核实账号状态后重试。",
    "QR_LIMIT": "操作过于频繁，请稍后再试。",
    "QR_UNAVAILABLE": "小米登录服务暂时不可用，请稍后重试。",
    "QR_SESSION": "扫码验证信息已失效，请重新获取二维码。",
    "QR_FROZEN": "此小米账号已被冻结，暂时无法登录。",
    "QR_CHALLENGE": "请先按小米官方提示完成账号安全验证，再重新扫码。",
    "QR_INVALID": "小米登录服务返回的信息无效，请重新扫码。",
    "QR_REJECTED": "小米账号未通过扫码验证，请重新扫码。",
    "QR_GONE": "本次扫码会话已结束，请重新绑定。",
    "QR_TIMEOUT": "等待扫码确认超时，请重新获取二维码。",
    "QR_EXPIRED": "二维码已过期，请重新获取二维码。",
    "QR_EXCHANGE": "已扫码，但未能取得音箱服务授权，请重新绑定。",
    "QR_SAVE": "无法保存账号授权，请检查 NAS 存储状态后重新绑定。",
}


def qr_image(value):
    # MIoT fetches the image with the QR session. Never fetch the login page as an image.
    if not isinstance(value, str) or len(value) > 350000:
        return ""
    prefix, _, encoded = value.partition(",")
    signatures = {"data:image/png;base64": (b"\x89PNG\r\n\x1a\n",),
                  "data:image/jpeg;base64": (b"\xff\xd8\xff",),
                  "data:image/gif;base64": (b"GIF87a", b"GIF89a")}
    if prefix not in signatures:
        return ""
    try:
        image = base64.b64decode(encoded, validate=True)
    except ValueError:
        return ""
    return value if len(image) <= 256 * 1024 and image.startswith(signatures[prefix]) else ""


def qr_status(result):
    # Never forward upstream descriptions, URLs or exceptions to the workbench.
    state = result.get("state")
    reason = result.get("message")
    account_id = result.get("account_id")
    if state == "success" and isinstance(account_id, str) and re.fullmatch(r"[0-9]+", account_id):
        return {"state": state, "message": "小米账号已绑定。"}
    if state in ("waiting", "scanned"):
        message = "等待授权中…"
        if reason == "QR_RETRY":
            message = "小米扫码服务暂时不可用，正在重试…"
        if reason == "QR_CONFIRMING":
            message = "已确认，正在获取音箱服务授权…"
        return {"state": state, "message": message}
    if state == "expired":
        return {"state": state, "message": QR_MESSAGES["QR_TIMEOUT" if reason == "QR_TIMEOUT" else "QR_EXPIRED"]}
    code = reason if isinstance(reason, str) and reason in QR_MESSAGES else "QR_INVALID"
    return {"state": "error", "message": QR_MESSAGES[code], "errorCode": code}


class Songloft:
    def __init__(self, engine, sandbox, *, logger=None, auth_http_fn=None):
        from xmhub_songloft.local_music import LocalMusic
        from xmhub_songloft.library import Library

        self.engine = engine
        self.sandbox = sandbox
        self._logger = logger
        self.port = urlsplit(engine.base_url).port
        self.token = ""
        self.login_lock = threading.Lock()
        self.settings_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active_cloud_targets = {}
        self._scan_maybe_active = False
        self.library = Library(self)
        self.local = LocalMusic(self)
        http_fn = auth_http_fn or default_http_request
        self._qr_manager = QrLoginManager(
            sid="mijia",
            on_completed=self._finalize_xiaomi_login,
            http_fn=http_fn,
            default_origin="",
            allow_link_only=True,
            qr_size=240,
            logger=self._logger,
            thread_prefix="sl-qr",
        )
        self._password_manager = PasswordLoginManager(
            sid="i.mi.com",
            on_completed=self._finalize_xiaomi_login,
            http_fn=http_fn,
            default_origin="",
            service_login_query="",
            require_pass_token=True,
            logger=self._logger,
            thread_prefix="sl-2fa",
        )

    def close(self):
        self._qr_manager.close()
        self._password_manager.close()

    def _finalize_xiaomi_login(self, session, _relogin_account_id=None):
        ac = session.get("accountCookies") or {}
        user_id = str(session.get("userId") or ac.get("userId") or "").strip()
        pass_token = str(ac.get("passToken") or "").strip()
        c_user_id = str(session.get("cUserId") or ac.get("cUserId") or "").strip()
        device_id = str(session.get("deviceId") or ac.get("deviceId") or "").strip()
        if not re.fullmatch(r"\d+", user_id) or not pass_token or pass_token.upper() == "EXPIRED":
            raise XiaomiAuthError("LOGIN_INCOMPLETE", "登录未返回有效的小米账号凭据，请重试。", 502)
        try:
            result = self.miot("/auth/token", {
                "account_id": user_id,
                "user_id": user_id,
                "pass_token": pass_token,
                "c_user_id": c_user_id,
                "device_id": device_id,
            })
        except ApiError as exc:
            code = exc.code if exc.code in QR_MESSAGES else "QR_EXCHANGE"
            raise XiaomiAuthError(code, QR_MESSAGES[code], exc.status) from None
        if result.get("state") != "success":
            reason = result.get("message")
            code = reason if isinstance(reason, str) and reason in QR_MESSAGES else "QR_EXCHANGE"
            raise XiaomiAuthError(code, QR_MESSAGES[code], 502)
        return {"id": user_id, "name": mask_user_id(user_id), "loggedIn": True}

    def _request(self, method, path, data, token, image=False, *, timeout=40):
        if not self.engine.state()["running"]:
            if hasattr(self, "library"):
                self.library.reset_migration()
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
            self.library.reset_migration()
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
                return True, "暂时无法确认音乐库扫描已结束"
            if self.library.pending_scan or not progress.get("status") or progress.get("status") in {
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

    def miot(self, path, data=None, *, method=None):
        http_method = method or ("POST" if data is not None else "GET")
        result = self.call("/jsplugin/miot" + path, method=http_method, data=data)
        if not isinstance(result, dict) or result.get("success") is not True:
            # Upstream errors can include URLs and account parameters.
            if path.startswith("/account"):
                reason = result.get("error") if isinstance(result, dict) else None
                if isinstance(reason, str) and reason.strip().lower() == "account not found":
                    raise ApiError("该小米账号已退出或不存在，请刷新后重试", 404, code="ACCOUNT_NOT_FOUND")
                raise ApiError("退出小米账号失败，请确认引擎已启动后重试", 502)
            if path.startswith("/auth/"):
                reason = result.get("error") if isinstance(result, dict) else None
                if isinstance(reason, str) and reason in QR_MESSAGES:
                    raise ApiError(QR_MESSAGES[reason], 502, code=reason)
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
        else:
            self.library.reset_migration()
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
        if path == "/api/auth/password/twofa-status":
            return self._password_manager.twofa_status(field(query, "flowId"))
        if path == "/api/devices":
            groups = self.miot("/mina/devices")["data"]
            return {"devices": [{"id": d["deviceID"], "name": d.get("alias") or d.get("name") or d["deviceID"],
                                 "accountId": group["account_id"]}
                                for group in groups for d in group.get("devices") or []]}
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
        if path in ("/api/engine/start", "/api/engine/stop"):
            if path.endswith("/start"):
                self.library.reset_migration()
                self.engine.start()
            else:
                self.local.close()
                self.engine.stop()
                self.library.reset_migration()
                with self._state_lock:
                    self._active_cloud_targets.clear()
                    self._scan_maybe_active = False
            return {}
        if path == "/api/auth/qrcode":
            try:
                started = self._qr_manager.start()
            except XiaomiAuthError as exc:
                code = exc.code if exc.code in QR_MESSAGES else "QR_INIT"
                raise ApiError(QR_MESSAGES[code], 502, code=code) from None
            image = qr_image(started.get("qrDataUrl"))
            link = started.get("loginUrl")
            if not isinstance(link, str) or not re.fullmatch(
                    r"https://(?:[a-z0-9-]+\.)*account\.xiaomi\.com(?::443)?(?:[/?#][^\s\\\x00-\x1f\x7f]*)?",
                    link, re.IGNORECASE | re.ASCII):
                link = ""
            if not (image or link):
                self._qr_manager.cancel(started["flowId"])
                raise ApiError(QR_MESSAGES["QR_INIT"], 502, code="QR_INIT")
            return {"accountId": started["flowId"], "qrUrl": image, "loginUrl": link}
        if path == "/api/auth/poll":
            try:
                detail = self._qr_manager.status_detail(field(data, "accountId"))
            except XiaomiAuthError as exc:
                if exc.code == "QR_FLOW_NOT_FOUND":
                    return {"state": "error", "message": QR_MESSAGES["QR_GONE"], "errorCode": "QR_GONE"}
                code = exc.code if exc.code in QR_MESSAGES else "QR_INVALID"
                return {"state": "error", "message": QR_MESSAGES[code], "errorCode": code}
            state = detail["status"]
            if state == "completed":
                return {"state": "success", "message": "小米账号已绑定。"}
            if state == "waiting":
                return {"state": "waiting", "message": "等待授权中…"}
            if state == "scanned":
                msg = "已确认，正在获取音箱服务授权…" if detail.get("confirming") else "等待授权中…"
                return {"state": "scanned", "message": msg}
            if state == "expired":
                code = "QR_TIMEOUT" if detail.get("errorCode") == "QR_TIMEOUT" else "QR_EXPIRED"
                return {"state": "expired", "message": QR_MESSAGES[code]}
            if state == "cancelled":
                return {"state": "error", "message": QR_MESSAGES["QR_GONE"], "errorCode": "QR_GONE"}
            code = detail.get("errorCode") if detail.get("errorCode") in QR_MESSAGES else "QR_INVALID"
            return {"state": "error", "message": QR_MESSAGES[code], "errorCode": code}
        if path == "/api/auth/cancel":
            self._qr_manager.cancel(field(data, "accountId"))
            return {}
        if path == "/api/auth/password/start":
            return self._password_manager.start(
                str(data.get("account") or ""),
                str(data.get("password") or ""),
                captcha_code=str(data.get("captchaCode") or ""),
                flow_id=str(data.get("flowId") or "").strip() or None,
            )
        if path == "/api/auth/password/captcha-refresh":
            return self._password_manager.refresh_captcha(field(data, "flowId"))
        if path == "/api/auth/password/verify":
            return self._password_manager.verify_2fa(field(data, "flowId"), field(data, "code"))
        if path == "/api/auth/password/twofa-select":
            return self._password_manager.select_2fa_channel(field(data, "flowId"), field(data, "channel"))
        if path == "/api/auth/password/cancel":
            self._password_manager.cancel(str(data.get("flowId") or "").strip())
            return {"cancelled": True}
        if path == "/api/auth/import":
            session = parse_curl_or_manual_credentials(data, require_pass_token=True)
            account = self._finalize_xiaomi_login(session, None)
            return {"account": account}
        if path == "/api/auth/logout":
            account_id = field(data, "accountId")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", account_id):
                raise ApiError("无效的小米账号标识", 400)
            self.miot("/account?" + urlencode({"account_id": account_id}), method="DELETE")
            with self._state_lock:
                for key in [k for k in self._active_cloud_targets if k[0] == account_id]:
                    self._active_cloud_targets.pop(key, None)
            return {"accountId": account_id, "loggedOut": True}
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
                    with self.local.hold_local_players(mac) as players:
                        result = self.miot(path[len("/api"):], command)
                        if path.endswith("/seek") and result.get("seekPending") is True:
                            self._set_cloud_playing(command["account_id"], command["device_id"], True)
                            return {"seekPending": True, "position": result["position"]}
                        if path.endswith("/toggle") and (result.get("data") or {}).get("state") == "paused":
                            self._set_cloud_playing(command["account_id"], command["device_id"], False)
                            return {}
                        self._set_cloud_playing(command["account_id"], command["device_id"], True)
                        for player in players:
                            player.close()
                return {}
            result = self.miot(path[len("/api"):], command)
            if path.endswith("/toggle") and (result.get("data") or {}).get("state") == "paused":
                self._set_cloud_playing(command["account_id"], command["device_id"], False)
            if path.endswith("/seek") and result.get("seekPending") is True:
                return {"seekPending": True, "position": result["position"]}
            return {}
        raise ApiError("接口不存在", 404)
