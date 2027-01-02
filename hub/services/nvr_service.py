"""Owner-scoped NVR control plane and authenticated playback gateway."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import re
import secrets
import subprocess
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from shared.plugin_runtime.download_bridge import (
    build_download_bridge_capabilities,
    sanitize_export_filename,
    stage_export_file,
)
from shared.plugin_runtime.media_relay import native_media_epoch
from shared.plugin_runtime.security import (
    DEFAULT_CSP, DataPoolSandbox, SecurityBoundaryError, ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler, extract_cookie_value, load_native_access_and_proxy_token,
    read_private_json, sigterm_shutdown_context,
)
from .nvr_engine import ManagedNvrEngine
from .nvr_media import NvrMedia


MEDIA_COOKIE = "xiaomi_nvr_media_session"
SOCKET = "/run/xiaomi-nvr/http.sock"
MAX_SNAPSHOT_PNG_BYTES = 8 * 1024 * 1024
SOURCE_FIELDS = {"mainUrl", "mainUsername", "mainPassword", "subUrl", "subUsername", "subPassword"}
SAVE_FIELDS = SOURCE_FIELDS | {"id", "name", "enabled", "recordingEnabled", "audioEnabled",
                               "keepMainPassword", "keepSubPassword", "retentionDays"}


def _forbidden():
    return SecurityBoundaryError("MEDIA_FORBIDDEN", "媒体授权已失效，请从当前入口重新打开录像。", 403)


class NvrHTTPServer(ZeroTrustPluginHTTPServer):
    def __init__(self, address, *, engine, media, install_state, **kwargs):
        self.engine = engine
        self.media = media
        self.install_state = Path(install_state)
        self._active_media_lock = threading.Lock()
        self._active_media_streams = 0
        # Grants last for one running installation, even across a rapid reinstall.
        self.media_key = secrets.token_bytes(32)
        self.ffmpeg_version = None
        if not kwargs.get("health_only"):
            try:
                version = subprocess.run(["/usr/bin/ffmpeg", "-version"], capture_output=True,
                                         timeout=3, check=True).stdout.splitlines()
                if version:
                    self.ffmpeg_version = version[0][:200].decode("ascii", "replace")
            except (OSError, subprocess.SubprocessError):
                pass
        super().__init__(address, NvrRequestHandler, plugin_id="nvr", ui_key="nvr",
                         cookie_name="xiaomi_nvr_session", session_header_name="X-Nvr-Session",
                         state_dir=engine.state_dir, default_dedicated_socket=SOCKET,
                         update_readiness_provider=(None if kwargs.get("health_only") else self.update_readiness),
                         **kwargs)

    def update_readiness(self) -> tuple[bool, str]:
        with self._active_media_lock:
            streams = self._active_media_streams
        if streams > 0:
            return True, "正在播放、回放或导出录像"
        prep = self.media.preparations
        with prep.lock:
            prep_active = any(
                job.state in ("queued", "running") and not job.cancel.is_set()
                for job in prep.jobs.values()
            )
        if prep_active:
            return True, "正在播放、回放或导出录像"
        cleanup_job = self.media.missing_cleanup.status().get("job")
        if isinstance(cleanup_job, dict) and cleanup_job.get("status") == "running":
            return True, "正在清理缺失录像索引"
        return False, ""

    def installation(self, entry):
        try:
            state = read_private_json(self.install_state, {})
            market_epoch = native_media_epoch(self.install_state)
        except (OSError, SecurityBoundaryError):
            raise _forbidden() from None
        if not isinstance(state, dict) or state.get("managed") is not True:
            raise _forbidden()
        manifest = state.get("manifest")
        if (str(state.get("userId", "")).removeprefix("u") != self.uid_num
                or not isinstance(manifest, dict) or manifest.get("id") != "nvr"
                or manifest.get("firstPartySocketBridge") is not True):
            raise _forbidden()
        if entry == "projection":
            if state.get("nativeProjected") is not True:
                raise _forbidden()
            return f"{market_epoch}:{state.get('nvrProjectionEpoch', '0')}"
        return market_epoch

    def media_signature(self, body):
        return hmac.new(self.media_key, body.encode("ascii"), hashlib.sha256).hexdigest()


class NvrRequestHandler(ZeroTrustPluginRequestHandler):
    def _content_security_policy(self, content_type):
        return DEFAULT_CSP + "; media-src 'self' blob:; worker-src 'self' blob:"

    def _entry(self, prefix):
        if self.server.dev and not self._has_valid_cgi_proxy_token():
            return "market", prefix
        if not self._has_valid_cgi_proxy_token() or not self._is_trusted_client():
            raise _forbidden()
        entry = self.headers.get("X-Xiaomi-Nvr-Entry")
        public = self.headers.get("X-Xiaomi-Nvr-Prefix", "")
        owner_base = rf"/plugin/u?{re.escape(self.server.uid_num)}"
        patterns = {"projection": owner_base + "/xmhubnvr", "market": owner_base + "/pluginhub/apps/nvr",
                    "lan": "(?:" + owner_base + "/pluginhub)?/apps/nvr"}
        if entry not in patterns or not re.fullmatch(patterns[entry], public):
            raise _forbidden()
        if (entry == "lan") != (self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None):
            raise _forbidden()
        return entry, public

    def _grant(self, prefix, session):
        entry, public = self._entry(prefix)
        projection_epoch = self.server.installation(entry)
        now = int(time.time())
        expiry = min(now + 600, session["expires"])
        if expiry <= now:
            raise _forbidden()
        parent = hashlib.sha256(session["token"].encode("ascii")).hexdigest()
        body = ".".join(map(str, (now, expiry, self.server.user_id, entry, self.server.revocations.epoch,
                                  projection_epoch, parent)))
        token = body + "." + self.server.media_signature(body)
        path = public + "/media/"
        cookie = (f"{MEDIA_COOKIE}={token}; Path={path}; HttpOnly; Secure; SameSite=None; "
                  f"Partitioned; Max-Age={expiry - now}")
        self._send_json(200, {"ok": True, "expiresAt": expiry, "ttlSec": expiry - now,
                              "mediaBasePath": path}, {"Set-Cookie": cookie})

    def _authorize_media(self, entry):
        if self.server.health_only:
            raise _forbidden()
        projection_epoch = self.server.installation(entry)
        if entry == "lan":
            if (self._has_valid_cgi_proxy_token() and self._is_trusted_client()
                    and self.headers.get("X-Xiaomi-LAN-Proxy-Token")):
                return
            raise _forbidden()
        token = extract_cookie_value(self.headers.get("Cookie"), MEDIA_COOKIE) or ""
        if len(token) > 384 or not token.isascii():
            raise _forbidden()
        try:
            body, sig = token.rsplit(".", 1)
            if not hmac.compare_digest(self.server.media_signature(body), sig):
                raise _forbidden()
            issued, expires, user, source, epoch, pin, parent = body.split(".")
            issued, expires, epoch = int(issued), int(expires), int(epoch)
        except ValueError:
            raise _forbidden() from None
        if (user != self.server.user_id or source != entry or pin != projection_epoch
                or not issued <= time.time() < expires or expires - issued > 900
                or epoch != self.server.revocations.epoch or self.server.revocations.is_digest_revoked(parent, epoch)):
            raise _forbidden()

        next_check = 0.0
        authorized = True
        def stream_allowed():
            nonlocal next_check, authorized
            now = time.monotonic()
            if not authorized or now < next_check:
                return authorized
            next_check = now + 2.0
            try:
                authorized = (pin == self.server.installation(entry)
                              and epoch == self.server.revocations.epoch
                              and not self.server.revocations.is_digest_revoked(parent, epoch))
            except (SecurityBoundaryError, OSError):
                authorized = False
            return authorized
        return stream_allowed

    def end_headers(self):
        self._media_response_started = True
        super().end_headers()

    def _media_request(self):
        self._media_response_started = False
        try:
            url = urlsplit(self.path)
            path = url.path
            owner = re.escape(self.server.uid_num)
            match = re.fullmatch(rf"/plugin/u?{owner}/(pluginhub/apps/nvr|xmhubnvr)(/media/.*)", path)
            if match:
                entry = "market" if match[1] == "pluginhub/apps/nvr" else "projection"
                subpath = match[2]
            elif path.startswith("/apps/nvr/media/"):
                entry, subpath = "lan", path[len("/apps/nvr"):]
            elif self.server.dev and self.parse_route()[1].startswith("/media/"):
                entry, subpath = "market", self.parse_route()[1]
            elif "/media/" in path:
                raise _forbidden()
            else:
                return False
            self._media_stream_allowed = self._authorize_media(entry)
            self.server.record_user_activity()
            with self.server._active_media_lock:
                if self.server._active_media_streams >= max(1, self.server.max_concurrent_requests - 2):
                    raise SecurityBoundaryError("NVR_MEDIA_BUSY", "同时播放的连接过多，请关闭不需要的播放器后重试", 503)
                self.server._active_media_streams += 1
            try:
                self.server.media.serve(self, subpath, parse_qs(url.query, keep_blank_values=True))
            finally:
                with self.server._active_media_lock:
                    self.server._active_media_streams = max(0, self.server._active_media_streams - 1)
        except SecurityBoundaryError as exc:
            if self._media_response_started:
                self.close_connection = True
            elif self.command == "HEAD":
                self.send_error(exc.status)
            else:
                self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except (ValueError, OSError):
            if self._media_response_started:
                self.close_connection = True
            else:
                self.send_error(400, "Invalid media request")
        return True

    def do_GET(self):
        if not self._media_request():
            super().do_GET()

    def do_HEAD(self):
        if not self._media_request():
            super().do_HEAD()

    def handle_api_get(self, base_prefix, sub_path, query):
        if not self._require_auth():
            return
        params = parse_qs(query, keep_blank_values=True)
        engine = self.server.engine
        if sub_path == "/api/state":
            entry, prefix = self._entry(base_prefix)
            result = engine.state()
            result["capabilities"] = {
                "hasFfmpeg": bool(self.server.ffmpeg_version), "ffmpegVersion": self.server.ffmpeg_version,
                "mediaBasePath": prefix + "/media/",
                "downloadBridge": build_download_bridge_capabilities(is_lan_direct=(entry == "lan")),
                "officialIpcNotice": "仅管理机主添加的 RTSP 摄像机，米家摄像机由原厂应用管理。",
            }
        elif sub_path == "/api/storage/dirs":
            result = {"directories": engine.sandbox.list_directories(params.get("parent", [""])[0])}
        elif sub_path == "/api/storage/time-zones":
            result = engine.storage_time_zones()
        elif sub_path == "/api/alerts/config":
            result = {"alerts": engine.alerts_config()}
        elif sub_path == "/api/recordings/days":
            result = self.server.media.days(params)
        elif sub_path == "/api/recordings/missing-cleanup/status":
            result = self.server.media.missing_cleanup.status()
        elif sub_path == "/api/recordings/timeline":
            result = self.server.media.timeline(params)
        elif sub_path in ("/api/recordings/bounds", "/api/recordings/coverage", "/api/recordings/locate", "/api/recordings/list"):
            history = self.server.media.history
            result = {"bounds": history.bounds, "coverage": history.coverage, "locate": history.locate,
                      "list": history.list}[sub_path.rsplit("/", 1)[1]](params)
        elif match := re.fullmatch(r"/api/recordings/preparations/([a-f0-9]{32})", sub_path):
            result = self.server.media.preparations.status(match[1])
        else:
            raise SecurityBoundaryError("NOT_FOUND", "接口不存在", 404)
        self._send_json(200, {"ok": True, **result})

    def handle_api_post(self, base_prefix, sub_path):
        session = self._require_auth(mutate=True)
        if not session:
            return
        engine = self.server.engine
        if sub_path == "/api/media/session":
            self._read_json_object(allowed_keys=set())
            self._grant(base_prefix, session)
            return
        if sub_path == "/api/auth/logout":
            self._read_json_object(allowed_keys=set())
            self.server.revocations.revoke(session["token"], session["expires"])
            self._send_json(200, {"ok": True})
            return
        if sub_path == "/api/snapshots/prepare-download":
            raw_ct = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if raw_ct != "image/png":
                self._drain_small_request_body()
                raise SecurityBoundaryError("INVALID_CONTENT_TYPE", "抓拍上传仅支持 image/png 格式", 400)
            if self._header_values("Transfer-Encoding"):
                self.close_connection = True
                raise SecurityBoundaryError("INVALID_CONTENT_LENGTH", "不支持分块传输请求体", 400)
            cl_values = self._header_values("Content-Length")
            if len(cl_values) > 1:
                self.close_connection = True
                raise SecurityBoundaryError("INVALID_CONTENT_LENGTH", "请求长度头重复", 400)
            raw_cl = cl_values[0].strip() if cl_values else "0"
            if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                self.close_connection = True
                raise SecurityBoundaryError("INVALID_CONTENT_LENGTH", "请求长度头格式无效", 400)
            length = int(raw_cl)
            if length < 24 or length > MAX_SNAPSHOT_PNG_BYTES:
                if length > 0:
                    self._drain_small_request_body(max_bytes=65536)
                self.close_connection = True
                raise SecurityBoundaryError(
                    "PAYLOAD_OUT_OF_BOUNDS",
                    f"抓拍 PNG 大小须在 24 B 到 {MAX_SNAPSHOT_PNG_BYTES} B 之间",
                    400,
                )
            raw_png = self._read_exact_body(length, timeout_sec=15.0)
            if len(raw_png) < 24 or raw_png[:8] != b"\x89PNG\r\n\x1a\n" or raw_png[12:16] != b"IHDR":
                raise SecurityBoundaryError("INVALID_PNG", "上传的数据不是有效的 PNG 图像", 400)
            qmap = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            raw_filename = (qmap.get("filename") or [""])[-1]
            safe_name = sanitize_export_filename(
                raw_filename,
                default_stem="nvr-snapshot",
                extension=".png",
            )
            result = stage_export_file(
                engine.sandbox,
                category="nvr-snapshots",
                filename=safe_name,
                payload=raw_png,
                mime_type="image/png",
                allowed_extensions=(".png",),
            )
        elif sub_path == "/api/storage/dirs":
            data = self._read_json_object(allowed_keys={"parent", "name"})
            if not isinstance(data.get("parent"), str) or not isinstance(data.get("name"), str):
                raise SecurityBoundaryError("INVALID_REQUEST", "需要父目录和目录名", 400)
            result = {"path": engine.sandbox.create_subdirectory(data["parent"], data["name"]),
                      "directories": engine.sandbox.list_directories(data["parent"])}
        elif sub_path in ("/api/recordings/bulk-delete/confirm", "/api/recordings/bulk-delete/submit",
                          "/api/recordings/bulk-delete/cancel"):
            action = sub_path.rsplit("/", 1)[1]
            keys = {"challengeId", "nonce", "issuedAtMs"}
            if action == "confirm":
                keys.add("confirmed")
            body = self._read_json_object(allowed_keys=keys, max_bytes=1024)
            result = self.server.media.history.bulk_action(action, body, session["token"])
        else:
            routes = {
                "/api/storage/config": ({"recordingDir", "retentionDays", "diskThresholdPercent", "segmentSeconds",
                                        "deviceTimeZone", "maxArchiveGb"}, engine.configure_storage),
                "/api/alerts/config": ({"enabled", "engineExit", "cameraOffline", "motionDetected",
                                        "storageQuota", "cooldownMinutes", "webhookUrl"}, engine.configure_alerts),
                "/api/storage/legacy-shm/clear": (set(), lambda _p: engine.clear_legacy_shm()),
                "/api/engine/action": ({"action"}, lambda p: engine.action(p.get("action"))),
                "/api/cameras/discover": ({"mode", "ipRange", "ports", "timeoutSec"}, engine.discover_cameras),
                "/api/cameras/onvif-resolve": ({"xaddr", "username", "password"}, engine.resolve_onvif_camera),
                "/api/cameras/probe": (SOURCE_FIELDS | {"cameraId"}, engine.probe_camera),
                "/api/cameras/save": (SAVE_FIELDS, engine.save_camera),
                "/api/cameras/recording-mode": ({"cameraId", "recordingMode", "motionSensitivity"},
                                                engine.set_recording_mode),
                "/api/cameras/recording-rules/save": ({"cameraId", "id", "name", "weekdays", "start", "end"},
                                                      engine.change_recording_rule),
                "/api/cameras/recording-rules/delete": ({"cameraId", "id"},
                                                        lambda p: engine.change_recording_rule(p, delete=True)),
                "/api/cameras/toggle": ({"id", "recordingEnabled", "audioEnabled"}, engine.toggle_camera),
                "/api/cameras/reprobe": ({"id"}, lambda p: engine.reprobe_camera(p.get("id"))),
                "/api/cameras/delete": ({"id", "confirmDelete"}, engine.delete_camera),
                "/api/recordings/prepare-download": ({"recordingId", "mode"}, self.server.media.prepare_download),
                "/api/recordings/missing-cleanup/start": ({"confirmed"}, self.server.media.missing_cleanup.start),
                "/api/recordings/missing-cleanup/dismiss": ({"jobId"}, self.server.media.missing_cleanup.dismiss),
                "/api/recordings/bulk-delete/count": ({"cameraId", "date", "hour", "minute"},
                    self.server.media.history.bulk_preview),
                "/api/recordings/bulk-delete/init": ({"cameraId", "date", "hour", "minute"},
                    lambda p: self.server.media.history.bulk_preview(p, session["token"])),
                "/api/recordings/delete-request": ({"cameraId", "recordingId"},
                    lambda p: self.server.media.history.request(p, session["token"])),
                "/api/recordings/delete-confirm": ({"confirmationId"},
                    lambda p: self.server.media.history.confirm(p, session["token"])),
                "/api/recordings/prepare-playback": ({"cameraId", "from", "to", "continuous"}, self.server.media.preparations.prepare),
                "/api/recordings/prepare-export": ({"cameraId", "from", "to"},
                                                     lambda p: self.server.media.preparations.prepare(p, export=True)),
                "/api/recordings/cancel-preparation": ({"jobId"},
                                                     lambda p: self.server.media.preparations.cancel(p.get("jobId"))),
            }
            if sub_path not in routes:
                self._drain_small_request_body()
                raise SecurityBoundaryError("NOT_FOUND", "接口不存在", 404)
            keys, action = routes[sub_path]
            body = self._read_json_object(allowed_keys=keys)
            result = action(body)
            if sub_path in ("/api/storage/config", "/api/engine/action"):
                self.server.media.invalidate_live()
            elif sub_path == "/api/cameras/toggle":
                if result.pop("audioChanged"):
                    self.server.media.invalidate_live(result["camera"]["id"])
            elif sub_path in ("/api/cameras/save", "/api/cameras/reprobe", "/api/cameras/delete"):
                self.server.media.invalidate_live(result["camera"]["id"] if "camera" in result else result["id"])
        self._send_json(200, {"ok": True, **result})


def main(argv=None):
    parser = argparse.ArgumentParser(description="Xiaomi NAS NVR gateway")
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "u10001"))
    parser.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1"])
    parser.add_argument("--port", type=int, default=18124)
    parser.add_argument("--unix-socket", default=SOCKET)
    parser.add_argument("--socket-group", default="www-data")
    parser.add_argument("--native-access-file", type=Path)
    parser.add_argument("--proxy-token-file", type=Path)
    parser.add_argument("--install-state", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, default=Path("/data/backup/plugins/nvr/state"))
    parser.add_argument("--ui-dir", type=Path, default=Path(os.environ.get("STATIC_DIR", "/data/plugin/nvr/current/ui")))
    parser.add_argument("--pool-mount", type=Path, default=Path("/nas/pool0"))
    args = parser.parse_args(argv)
    os.umask(0o077)
    sandbox = DataPoolSandbox(args.pool_mount, args.user_id, require_ready=True, require_mount=True)
    owner = sandbox.owner_id
    admins, token = load_native_access_and_proxy_token(native_access_file=args.native_access_file,
                                                       proxy_token_file=args.proxy_token_file, owner_uid=owner)
    with sigterm_shutdown_context() as (stop, register, dispatched), ExitStack() as stack:
        engine = ManagedNvrEngine(args.state_dir, sandbox, Path("/data/plugin/nvr/current/bin/mibee-nvr"))
        media = NvrMedia(engine, sandbox)
        engine.set_locked_ids_provider(media.preparations.locked_recording_ids)
        stack.callback(media.close)
        stack.callback(engine.close)
        config = dict(engine=engine, media=media, user_id=owner, install_state=args.install_state)
        gateway = stack.enter_context(NvrHTTPServer(args.unix_socket, **config, ui_dir=args.ui_dir,
                                                   socket_group=args.socket_group, cgi_proxy_token=token,
                                                   trusted_proxy=True, admin_users=admins))
        health = stack.enter_context(NvrHTTPServer((args.host, args.port), **config, health_only=True))
        threading.Thread(target=health.serve_forever, daemon=True, name="nvr-health").start()
        stack.callback(health.shutdown)
        engine.restore()
        register(gateway)
        if not stop.is_set() or dispatched[0]:
            gateway.serve_forever()
        register(None)
    return 0
