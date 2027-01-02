"""HTTP control, parent-session revocation and media resource authorization."""

from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from hub.notification_reporter import HubNotificationReporter
from hub.security import DataPoolSandbox
from hub.nvr_transport import revoke_native_media
from adapters.nvr.runtime.xmhub_nvr.service import ManagedNvrEngine, NvrHTTPServer, NvrMedia
from tests._helpers import start_test_server
from tests.test_nvr_media import SAMPLE_MP4


class NvrGatewayTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        sandbox = DataPoolSandbox(root / "pool", "u10001", require_ready=True)
        sandbox.data_root.mkdir(parents=True)
        engine_rep = HubNotificationReporter("nvr", "摄像头录像", enabled=False)
        self.addCleanup(engine_rep.close, 2.0)
        engine = ManagedNvrEngine(root / "state", sandbox, root / "unused-binary", notification_reporter=engine_rep)
        self.addCleanup(engine.close)
        media_rep = HubNotificationReporter("nvr", "摄像头录像", enabled=False)
        self.addCleanup(media_rep.close, 2.0)
        media = NvrMedia(engine, sandbox, notification_reporter=media_rep)
        self.addCleanup(media.close)
        self.installed = root / "nvr.json"
        self.state = {"managed": True, "userId": "u10001", "nativeProjected": True,
                      "manifest": {"id": "nvr", "firstPartySocketBridge": True}}
        self.installed.write_text(json.dumps(self.state))
        self.public = "/plugin/10001/xmhubnvr"
        self.control = "/plugin/u10001/nvr"
        self.server = NvrHTTPServer(("127.0.0.1", 0), engine=engine, media=media,
                                    install_state=self.installed, trusted_proxy=True, cgi_proxy_token="fixture-gateway",
                                    ui_dir=Path(__file__).resolve().parents[1] / "adapters/nvr/ui")
        self.addCleanup(self.server.server_close)
        start_test_server(self.server)
        self.addCleanup(self.server.shutdown)
        self.proxy = {"X-Xiaomi-Proxy-Token": "fixture-gateway", "X-Xiaomi-Authenticated-User": "u10001",
                      "X-Xiaomi-Nvr-Entry": "projection", "X-Xiaomi-Nvr-Prefix": self.public}
        status, html, headers = self.request("GET", self.control + "/", self.proxy)
        self.assertEqual(status, 200)
        self.assertIn("media-src 'self' blob:", headers["Content-Security-Policy"])
        self.headers = {**self.proxy, "X-Nvr-Session": re.search(rb'name="session-token" content="([^"]+)', html)[1].decode(),
                        "X-CSRF-Token": re.search(rb'name="csrf-token" content="([^"]+)', html)[1].decode()}
        self.sandbox = sandbox
        self.db = engine.state_dir / "nvr.db"

    def request(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            conn.request(method, path, headers=headers or {}, body=None if body is None else json.dumps(body))
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            conn.close()

    def post(self, path, body):
        status, data, headers = self.request("POST", self.control + path, self.headers, body)
        self.assertEqual(status, 200, data)
        return json.loads(data), headers

    def test_range_preparations_keep_control_csrf_and_media_cookie_boundaries(self):
        manager = self.server.media.preparations
        job_id = "a" * 32
        body = {"cameraId":"cam", "from":"2026-10-01T01:00:00Z", "to":"2026-10-01T01:02:00Z"}
        queued = {"jobId":job_id, "state":"queued"}
        with patch.object(manager, "prepare", return_value=queued) as prepare:
            missing_csrf = {**self.headers, "X-CSRF-Token":""}
            for route in ("prepare-playback", "prepare-export"):
                endpoint = self.control + "/api/recordings/" + route
                self.assertEqual(self.request("POST", endpoint, missing_csrf, body)[0], 403)
                prepare.assert_not_called()
                self.assertEqual(self.request("POST", endpoint, self.headers, {**body,"path":"/etc/passwd"})[0], 400)
                prepare.assert_not_called()
            result, _ = self.post("/api/recordings/prepare-playback", body)
            self.assertEqual(result["jobId"], job_id)
            prepare.assert_called_once_with(body)
            prepare.reset_mock()
            self.post("/api/recordings/prepare-export", body)
            prepare.assert_called_once_with(body, export=True)
        status_path = self.control + "/api/recordings/preparations/" + job_id
        with patch.object(manager, "status", return_value=queued) as status:
            self.assertIn(self.request("GET", status_path)[0], (401,403))
            status.assert_not_called()
            self.assertEqual(self.request("GET", status_path, self.headers)[0], 200)
            status.assert_called_once_with(job_id)
        with patch.object(manager, "cancel", return_value={"jobId":job_id,"state":"cancelled"}) as cancel:
            self.assertEqual(self.request("POST", self.control + "/api/recordings/cancel-preparation",
                                          missing_csrf, {"jobId":job_id})[0], 403)
            cancel.assert_not_called()
            self.post("/api/recordings/cancel-preparation", {"jobId":job_id})
            cancel.assert_called_once_with(job_id)

        def serve(handler, actual_job, asset):
            self.assertEqual((actual_job,asset),(job_id,"index.m3u8"))
            data = b"#EXTM3U\n#EXT-X-ENDLIST\n"
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)

        media_url = self.public + f"/media/prepared/{job_id}/index.m3u8"
        with patch.object(manager, "serve", side_effect=serve) as served:
            self.assertEqual(self.request("GET", media_url)[0], 403)
            self.assertEqual(self.request("GET", media_url, self.headers)[0], 403)
            served.assert_not_called()
            _, headers = self.post("/api/media/session", {})
            cookie = {"Cookie":headers["Set-Cookie"].split(";",1)[0]}
            self.assertEqual(self.request("GET", media_url, cookie)[:2], (200,b"#EXTM3U\n#EXT-X-ENDLIST\n"))
            self.post("/api/auth/logout", {})
            self.assertEqual(self.request("GET", media_url, cookie)[0], 403)
            self.assertEqual(served.call_count,1)

    def test_control_to_range_and_media_grant_lifecycle(self):
        logical = self.sandbox.default_logical_root
        folder, _ = self.post("/api/storage/dirs", {"parent": logical, "name": "NVR"})
        self.assertIn(folder["path"], folder["directories"])
        st_nul, nul_body, _ = self.request("POST", self.control + "/api/storage/dirs", self.headers, {"parent": logical, "name": "NUL"})
        self.assertEqual((st_nul, json.loads(nul_body)["errorCode"]), (400, "INVALID_SUBFOLDER_NAME"))
        st_case, case_body, _ = self.request("POST", self.control + "/api/storage/dirs", self.headers, {"parent": logical, "name": "nvr"})
        self.assertEqual((st_case, json.loads(case_body)["errorCode"]), (409, "SUBFOLDER_CASE_CONFLICT"))
        status, zones, _ = self.request("GET", self.control + "/api/storage/time-zones", self.headers)
        self.assertEqual(status, 200)
        self.assertIn("UTC", json.loads(zones)["timeZones"])
        storage = {"recordingDir": folder["path"], "retentionDays": 10, "diskThresholdPercent": 85}
        for fields in ({"segmentSeconds": 0}, {"deviceTimeZone": "Unknown/Location"}):
            self.assertEqual(self.request("POST", self.control + "/api/storage/config", self.headers,
                                          {**storage, **fields})[0], 400)
        saved, _ = self.post("/api/storage/config", {**storage, "segmentSeconds": 120, "deviceTimeZone": "UTC"})
        self.assertEqual((saved["storage"]["segmentSeconds"], saved["storage"]["deviceTimeZone"]), (120, "UTC"))
        # Directory-only clients preserve the newly configured fields.
        self.post("/api/storage/config", storage)
        # Offline source. Failure to find ffprobe still permits a saved camera.
        with patch("adapters.nvr.runtime.xmhub_nvr.rtsp.FFPROBE", str(self.db.parent / "missing-probe")):
            camera, _ = self.post("/api/cameras/save", {"name": "Fixture", "mainUrl": "rtsp://192.0.2.2/main",
                                                         "mainUsername": "fixture", "mainPassword": "probe-private"})
        cam = camera["camera"]["id"]
        self.assertEqual(camera["camera"]["recordingMode"], "continuous")
        mode = {"cameraId": cam, "recordingMode": "motion", "motionSensitivity": "high"}
        self.assertEqual(self.request("POST", self.control + "/api/cameras/recording-mode", self.headers,
                                      {**mode, "motionSensitivity": "auto"})[0], 400)
        changed, _ = self.post("/api/cameras/recording-mode", mode)
        self.assertEqual(changed["camera"]["motionSensitivity"], "high")
        with patch.object(self.server.media, "invalidate_live") as invalidate:
            switched, _ = self.post("/api/cameras/toggle", {"id": cam, "recordingEnabled": False, "audioEnabled": True})
            self.assertNotIn("audioChanged", switched)
            invalidate.assert_not_called()
            self.post("/api/cameras/toggle", {"id": cam, "audioEnabled": False})
            invalidate.assert_called_once_with(cam)
        status, state, _ = self.request("GET", self.control + "/api/state", self.headers)
        self.assertEqual(status, 200)
        self.assertNotIn(b"probe-private", state)
        state_json = json.loads(state)
        self.assertEqual(state_json["cameras"][0]["recordingMode"], "motion")
        self.assertEqual(state_json["capabilities"]["mediaBasePath"], self.public + "/media/")
        self.assertEqual(
            state_json["capabilities"]["downloadBridge"],
            {"androidNormalDownload": True, "windowsMicroApp": True, "browserHttp": False},
        )
        self.assertEqual(state_json["storage"]["segmentSeconds"], 120)
        self.assertEqual(state_json["deviceTimeZone"], "UTC")

        lan_proxy = {
            "X-Xiaomi-LAN-Proxy-Token": "fixture-gateway",
            "X-Xiaomi-Authenticated-User": "u10001",
            "X-Xiaomi-Nvr-Entry": "lan",
            "X-Xiaomi-Nvr-Prefix": "/apps/nvr",
        }
        lan_html_status, lan_html, _ = self.request("GET", self.control + "/", lan_proxy)
        self.assertEqual(lan_html_status, 200)
        lan_session = re.search(rb'name="session-token" content="([^"]+)', lan_html)[1].decode()
        lan_state_status, lan_state, _ = self.request(
            "GET", self.control + "/api/state", {**lan_proxy, "X-Nvr-Session": lan_session}
        )
        self.assertEqual(lan_state_status, 200)
        self.assertEqual(
            json.loads(lan_state)["capabilities"]["downloadBridge"],
            {"androidNormalDownload": False, "windowsMicroApp": False, "browserHttp": True},
        )
        sample = self.sandbox.data_root / "NVR" / cam / "fixture.mp4"
        sample.parent.mkdir()
        sample.write_bytes(SAMPLE_MP4)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE recordings(id,camera_id,file_path,format,started_at,ended_at,duration,file_size)")
            db.execute("INSERT INTO recordings VALUES(?,?,?,?,?,?,?,?)",
                       ("rec", cam, str(sample), "h264", "2026-10-01 01:00:00", "2026-10-01 01:00:08",
                        8, sample.stat().st_size))
            db.execute("ALTER TABLE recordings ADD COLUMN archived INTEGER DEFAULT 0")
        download, _ = self.post("/api/recordings/prepare-download", {"recordingId": "rec", "mode": "original"})
        self.assertEqual(download["fileServicePath"], f"/pool0/data/NVR/{cam}/fixture.mp4")
        request_headers = {**self.headers, "X-CSRF-Token": ""}
        self.assertEqual(self.request("POST", self.control + "/api/media/session", request_headers, {})[0], 403)
        grant, headers = self.post("/api/media/session", {})
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        for attr in ("HttpOnly", "Secure", "SameSite=None", "Partitioned", "Max-Age=600",
                     "Path=" + grant["mediaBasePath"]):
            self.assertIn(attr, headers["Set-Cookie"])
        url = self.public + "/media/recordings/rec/file"
        self.assertEqual(self.request("GET", url)[0], 403)
        self.assertEqual(self.request("GET", url, {"Cookie": cookie + "x"})[0], 403)
        self.assertEqual(self.request("GET", url.replace("xmhubnvr", "pluginhub/apps/nvr"), {"Cookie": cookie})[0], 403)
        self.assertEqual(self.request("GET", url.replace("10001", "10002"), {"Cookie": cookie})[0], 403)
        now = int(time.time())
        fields = cookie.split("=", 1)[1].split(".")
        for start, end in ((now-62, now-2), (now, now+901)):
            body = ".".join([str(start), str(end), *fields[2:-1]])
            oversized = "xiaomi_nvr_media_session=" + body + "." + self.server.media_signature(body)
            self.assertEqual(self.request("GET", url, {"Cookie": oversized})[0], 403)
        self.assertEqual(self.request("HEAD", url, {"Cookie": cookie})[:2], (200, b""))
        status, data, headers = self.request("GET", url, {"Cookie": cookie, "Range": "bytes=1-4"})
        self.assertEqual((status, data, headers["Content-Range"]), (206, SAMPLE_MP4[1:5], f"bytes 1-4/{len(SAMPLE_MP4)}"))
        self.assertEqual(self.request("GET", url, {"Cookie": cookie, "Range": f"bytes={len(SAMPLE_MP4)}-"})[0], 416)
        self.installed.write_text(json.dumps({**self.state, "nativeProjected": False}))
        self.assertEqual(self.request("GET", url, {"Cookie": cookie})[0], 403)
        self.installed.write_text(json.dumps({**self.state, "nvrProjectionEpoch": "next"}))
        self.assertEqual(self.request("GET", url, {"Cookie": cookie})[0], 403)
        _, headers = self.post("/api/media/session", {})
        fresh = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
        self.assertEqual(self.request("GET", url, fresh)[0], 200)
        revoke_native_media(self.installed)
        self.assertEqual(self.request("GET", url, fresh)[0], 403)
        _, headers = self.post("/api/media/session", {})
        fresh = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
        self.installed.unlink()
        self.assertEqual(self.request("GET", url, fresh)[0], 403)
        self.installed.write_text(json.dumps({**self.state, "nvrProjectionEpoch": "next"}))
        history = self.control + "/api/recordings/"
        status, body, _ = self.request("GET", history + "bounds?cameraId=" + cam, self.headers)
        self.assertEqual((status, json.loads(body)["firstStart"]), (200, "2026-10-01T01:00:00Z"))
        base = "/api/recordings/bulk-delete/"
        selection = {"cameraId": cam, "date": "2026-10-01"}
        self.assertEqual(self.post(base + "count", selection)[0], {"ok": True, "count": 1})
        challenge = self.post(base + "init", selection)[0]["challenge"]
        ticket = {k: challenge[k] for k in ("challengeId", "issuedAtMs", "nonce")}
        for action, payload in (("count", selection), ("init", selection), ("confirm", {**ticket, "confirmed": True}),
                                ("submit", ticket), ("cancel", ticket)):
            self.assertEqual(self.request("POST", self.control + base + action, request_headers, payload)[0], 403)
        self.assertEqual(self.post(base + "confirm", {**ticket, "confirmed": True})[0]["confirmed"], True)
        self.assertEqual(self.request("POST", self.control + base + "submit", self.headers, ticket)[0], 409)
        self.assertTrue(self.post(base + "cancel", ticket)[0]["cancelled"])
        selected = {"cameraId": cam, "recordingId": "rec"}
        self.assertEqual(self.request("POST", history + "delete-request", request_headers, selected)[0], 403)
        result, _ = self.post("/api/recordings/delete-request", selected)
        confirm = {"confirmationId": result["confirmationId"]}
        self.assertEqual(self.request("POST", history + "delete-confirm", request_headers, confirm)[0], 403)
        self.assertEqual(self.post("/api/recordings/delete-confirm", confirm)[0]["deleted"], True)
        self.assertEqual(self.request("POST", history + "delete-confirm", self.headers, confirm)[0], 409)
        self.assertEqual(sample.read_bytes(), SAMPLE_MP4)
        self.post("/api/auth/logout", {})
        self.assertEqual(self.request("GET", url, fresh)[0], 403)

    def test_snapshot_prepare_download_validation_and_bounded_cleanup(self):
        minimal_png = (
            b"\x89PNG\r\n\x1a\n"
            b"\x00\x00\x00\rIHDR"
            b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"
            b"\x90wS\xde\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        endpoint = self.control + "/api/snapshots/prepare-download?filename=../cam%201:test.png"

        def post_raw(path, raw_body, headers):
            conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
            try:
                conn.request("POST", path, body=raw_body, headers=headers)
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read())
            finally:
                conn.close()

        # Missing CSRF rejected
        st_csrf, _ = post_raw(
            endpoint,
            minimal_png,
            {**self.headers, "X-CSRF-Token": "", "Content-Type": "image/png"},
        )
        self.assertEqual(st_csrf, 403)

        # Wrong Content-Type rejected
        st_ct, body_ct = post_raw(
            endpoint,
            minimal_png,
            {**self.headers, "Content-Type": "application/json"},
        )
        self.assertEqual((st_ct, body_ct["errorCode"]), (400, "INVALID_CONTENT_TYPE"))

        # Invalid PNG magic rejected
        st_bad, body_bad = post_raw(
            endpoint,
            b"NOT_A_PNG_IMAGE_PAYLOAD_12345678",
            {**self.headers, "Content-Type": "image/png"},
        )
        self.assertEqual((st_bad, body_bad["errorCode"]), (400, "INVALID_PNG"))

        # Oversized body (>8 MiB) rejected
        with patch("adapters.nvr.runtime.xmhub_nvr.service.MAX_SNAPSHOT_PNG_BYTES", 64):
            st_big, body_big = post_raw(
                endpoint,
                minimal_png + (b"\x00" * 64),
                {**self.headers, "Content-Type": "image/png"},
            )
            self.assertEqual((st_big, body_big["errorCode"]), (400, "PAYLOAD_OUT_OF_BOUNDS"))

        # Valid PNG stages into PluginHub-Exports/nvr-snapshots/ with sanitized filename
        st_ok, ok_body = post_raw(
            endpoint,
            minimal_png,
            {**self.headers, "Content-Type": "image/png"},
        )
        self.assertEqual(st_ok, 200, ok_body)
        self.assertEqual(ok_body["filename"], "cam 1_test.png")
        self.assertEqual(ok_body["fileServicePath"], "/pool0/data/PluginHub-Exports/nvr-snapshots/cam 1_test.png")
        staged = self.sandbox.data_root / "PluginHub-Exports" / "nvr-snapshots" / "cam 1_test.png"
        self.assertTrue(staged.is_file())
        self.assertEqual(staged.read_bytes(), minimal_png)

    def test_state_exposes_legacy_shm_and_clear_enforces_csrf(self):
        engine = self.server.engine
        shm_dir = Path(self.db.parent) / "fake-shm"
        shm_dir.mkdir()
        engine._legacy_shm_dir = shm_dir
        self.db.write_bytes(b"SQLite format 3\x00")
        db_stat = os.lstat(self.db)
        shm_name = f"sqlite-shm-{db_stat.st_ino:x}-{db_stat.st_dev:x}"
        (shm_dir / shm_name).write_bytes(b"\x00" * 128)

        st_code, st_raw, _ = self.request("GET", self.control + "/api/state", self.headers)
        self.assertEqual(st_code, 200)
        self.assertEqual(
            json.loads(st_raw)["legacyShm"],
            {"count": 1, "files": [{"name": shm_name, "sizeBytes": 128}]},
        )

        # Missing CSRF rejected on clear endpoint.
        csrf_code, _, _ = self.request(
            "POST",
            self.control + "/api/storage/legacy-shm/clear",
            {**self.headers, "X-CSRF-Token": ""},
            {},
        )
        self.assertEqual(csrf_code, 403)
        self.assertTrue((shm_dir / shm_name).exists())

        cleared, _ = self.post("/api/storage/legacy-shm/clear", {})
        self.assertEqual(cleared, {"ok": True, "cleared": 1, "legacyShm": {"count": 0, "files": []}})
        self.assertFalse((shm_dir / shm_name).exists())

    def test_onvif_discover_and_resolve_enforce_csrf_ssrf_and_mark_existing_cameras(self):
        missing_csrf = {**self.headers, "X-CSRF-Token": ""}
        self.assertEqual(
            self.request("POST", self.control + "/api/cameras/discover", missing_csrf, {"mode": "lan"})[0],
            403,
        )
        self.assertEqual(
            self.request(
                "POST",
                self.control + "/api/cameras/onvif-resolve",
                missing_csrf,
                {"xaddr": "http://192.168.31.120:80/onvif/device_service"},
            )[0],
            403,
        )
        # Unexpected field rejected with 400.
        self.assertEqual(
            self.request("POST", self.control + "/api/cameras/discover", self.headers, {"mode": "lan", "evil": 1})[0],
            400,
        )
        # Public / loopback / oversized ranges rejected before scanning.
        self.assertEqual(
            self.request("POST", self.control + "/api/cameras/discover", self.headers, {"mode": "range", "ipRange": "8.8.8.0/28"})[0],
            403,
        )
        self.assertEqual(
            self.request("POST", self.control + "/api/cameras/discover", self.headers, {"mode": "range", "ipRange": "127.0.0.1-127.0.0.5"})[0],
            403,
        )
        self.assertEqual(
            self.request("POST", self.control + "/api/cameras/discover", self.headers, {"mode": "range", "ipRange": "192.168.0.0/22"})[0],
            400,
        )

        # Save an existing camera at 192.168.31.120 and verify discover marks it alreadyAdded.
        with patch("adapters.nvr.runtime.xmhub_nvr.rtsp.FFPROBE", str(self.db.parent / "missing-probe")):
            saved, _ = self.post("/api/cameras/save", {"name": "门口", "mainUrl": "rtsp://192.168.31.120:554/main"})
        saved_id = saved["camera"]["id"]

        fake_devices = [
            {
                "id": "urn:uuid:cam-120",
                "ip": "192.168.31.120",
                "port": 80,
                "xaddr": "http://192.168.31.120:80/onvif/device_service",
                "name": "DoorCam",
                "manufacturer": "Acme",
                "model": "IPC-1",
                "hardware": "IPC-1",
                "source": "ws-discovery",
            },
            {
                "id": "urn:uuid:cam-125",
                "ip": "192.168.31.125",
                "port": 8000,
                "xaddr": "http://192.168.31.125:8000/onvif/device_service",
                "name": "YardCam",
                "manufacturer": "Acme",
                "model": "IPC-2",
                "hardware": "IPC-2",
                "source": "ws-discovery",
            },
        ]
        with patch("adapters.nvr.runtime.xmhub_nvr.onvif.discover_ws_discovery", return_value=fake_devices):
            discovered, _ = self.post("/api/cameras/discover", {"mode": "lan"})
        self.assertEqual(len(discovered["devices"]), 2)
        by_ip = {d["ip"]: d for d in discovered["devices"]}
        self.assertTrue(by_ip["192.168.31.120"]["alreadyAdded"])
        self.assertEqual(by_ip["192.168.31.120"]["existingCameraId"], saved_id)
        self.assertEqual(by_ip["192.168.31.120"]["existingCameraName"], "门口")
        self.assertFalse(by_ip["192.168.31.125"]["alreadyAdded"])

        # Resolve route delegates cleanly and rejects public xaddr with 403.
        self.assertEqual(
            self.request(
                "POST",
                self.control + "/api/cameras/onvif-resolve",
                self.headers,
                {"xaddr": "http://8.8.8.8:80/onvif/device_service"},
            )[0],
            403,
        )
        fake_resolved = {
            "device": {
                "ip": "192.168.31.125",
                "port": 8000,
                "xaddr": "http://192.168.31.125:8000/onvif/device_service",
                "manufacturer": "Acme",
                "model": "IPC-2",
                "firmwareVersion": "1.0",
                "serialNumber": "SN2",
                "suggestedName": "Acme IPC-2",
            },
            "mainUrl": "rtsp://192.168.31.125:554/stream1",
            "subUrl": "rtsp://192.168.31.125:554/stream2",
            "profiles": [],
        }
        with patch("adapters.nvr.runtime.xmhub_nvr.onvif.resolve_onvif_camera", return_value=fake_resolved):
            resolved, _ = self.post(
                "/api/cameras/onvif-resolve",
                {"xaddr": "http://192.168.31.125:8000/onvif/device_service", "username": "admin", "password": "secret"},
            )
        self.assertEqual(resolved["mainUrl"], "rtsp://192.168.31.125:554/stream1")
        self.assertEqual(resolved["subUrl"], "rtsp://192.168.31.125:554/stream2")
