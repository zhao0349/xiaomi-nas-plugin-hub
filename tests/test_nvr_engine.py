"""Tests for managed NVR engine configuration, recording rules, timezone handling, and supervision."""

import json
import io
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from hub import log_utils, security
from hub.notification_reporter import HubNotificationReporter
from hub.security import DataPoolSandbox, SecurityBoundaryError
import tests._nvr_fixtures  # noqa: F401
from xmhub_nvr import engine as nvr_engine, engine_config as nvr_engine_config, rtsp as nvr_rtsp


class NvrEngineTest(unittest.TestCase):
    def _make_engine(self, state_dir: Path | None = None, **kwargs) -> nvr_engine.ManagedNvrEngine:
        reporter = kwargs.get("notification_reporter")
        if reporter is None:
            reporter = HubNotificationReporter("nvr", "摄像头录像", enabled=False)
            kwargs["notification_reporter"] = reporter
        self.addCleanup(reporter.close, 2.0)
        engine = nvr_engine.ManagedNvrEngine(
            state_dir if state_dir is not None else self.base / "state",
            self.sandbox,
            self.binary,
            **kwargs,
        )
        self.addCleanup(engine.close)
        return engine

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.pool = self.base / "pool"
        self.library = self.pool / "u01/data/clips"
        self.library.mkdir(parents=True)
        self.sandbox = DataPoolSandbox(self.pool, "u01", require_mount=True, mount_checker=lambda _: True)
        self.binary = self.base / "mibee-nvr"
        self.binary.touch()
        self.engine = self._make_engine()
        self.storage = {"recordingDir": "/nas/pool0/u01/data/clips", "diskThresholdPercent": 85, "retentionDays": 30}

    def test_openwrt_timezone_and_copied_localtime_preserve_local_offset(self):
        def read(path, *args, **kwargs):
            if str(path) == "/etc/TZ":
                return "CST-8\n"
            raise FileNotFoundError(path)
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "read_text", read), \
                patch.object(Path, "resolve", return_value=Path("/etc/localtime")):
            self.assertEqual("Etc/GMT-8", nvr_engine_config._device_time_zone())
        local = datetime(2026, 12, 1, tzinfo=timezone(timedelta(hours=8)))
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "read_text", side_effect=OSError), \
                patch.object(Path, "resolve", return_value=Path("/etc/localtime")), \
                patch.object(nvr_engine_config, "datetime") as clock:
            clock.now.return_value.astimezone.return_value = local
            self.assertEqual("Etc/GMT-8", nvr_engine_config._device_time_zone())

    def test_weekly_rules_are_persisted_and_applied_to_only_the_selected_camera(self):
        tracks = {"main": {"available": True, "videoCodec": "hevc"}, "sub": {"available": False}}
        with patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            cam = self.engine.save_camera({"name": "一号", "mainUrl": "rtsp://192.168.8.4/one"})["camera"]["id"]
            other = self.engine.save_camera({"name": "二号", "mainUrl": "rtsp://192.168.8.4/two"})["camera"]["id"]
        data = {"cameraId": cam, "name": " 周日 全天 ", "weekdays": [7], "start": "00:00", "end": "24:00"}
        self.assertEqual(self.engine.camera(cam)["recordingRules"], [])
        with patch.object(self.engine, "_alive", return_value=True), patch.object(self.engine, "api_json") as api, \
                patch.object(self.engine, "_stop") as stop, patch.object(self.engine, "process", Mock(pid=42)), \
                patch.object(self.engine, "_live_summary", return_value=({cam: {"status": "recording", "is_recording": True}}, True)) as live:
            camera = self.engine.change_recording_rule(data)["camera"]
            self.assertTrue(camera["online"] and camera["recording"])
            rule, = camera["recordingRules"]
            self.assertEqual(rule["name"], "周日 全天")
            ranges = [{"start": "00:00", "end": "00:00", "days_of_week": [0]}]
            path = "/api/cameras/" + cam
            api.assert_called_once_with(path, update={"recording_schedule": {"time_ranges": ranges}})
            for invalid in ({"name": "a\tb"}, {"name": "名称/一"}, {"name": "长" * 33}, {"weekdays": []},
                            {"weekdays": [False]}, {"weekdays": [0]}, {"start": "24:00"}, {"end": "00:00"},
                            {"start": "23:00", "end": "06:00"}, {"end": "24:01"}):
                with self.assertRaises(SecurityBoundaryError) as error:
                    self.engine.change_recording_rule({**data, **invalid})
                self.assertEqual(error.exception.status, 400)
            self.assertEqual(api.call_count, 1)
            self.engine.change_recording_rule({**data, "name": "上午", "start": "08:00", "end": "12:00",
                                               "weekdays": [7, 1]})
            self.assertEqual(self.engine.camera(other)["recordingRules"], [])
            live.return_value = ({cam: {"status": "recording", "is_recording": False}}, True)
            camera = self.engine.toggle_camera({"id": cam, "recordingEnabled": False})["camera"]
            self.assertTrue(camera["online"])
            self.assertFalse(camera["recording"])
            api.assert_called_with(path, update={"recording_enabled": False})
            stop.assert_not_called()
        loaded = self._make_engine()
        loaded.save_camera({"id": cam, "name": "改名保留规则", "keepMainPassword": True})
        yaml = loaded._yaml(self.library)
        selected = next(c for c in yaml["cameras"] if c["id"] == cam)
        self.assertEqual(selected["recording_schedule"]["time_ranges"], ranges + [
            {"days_of_week": [1, 0], "start": "08:00", "end": "12:00"}])
        self.assertFalse(selected["recording_enabled"])
        self.assertNotIn("recording_schedule", next(c for c in yaml["cameras"] if c["id"] == other))
        self.assertEqual(yaml["timezone"], loaded.device_time_zone)
        with patch.object(loaded, "_alive", return_value=True), patch.object(loaded, "api_json") as api:
            api.side_effect = SecurityBoundaryError("ENGINE_API_FAILED", "update failed", 502)
            with self.assertRaises(SecurityBoundaryError):
                loaded.change_recording_rule({"cameraId": cam, "id": rule["id"]}, delete=True)
            self.assertEqual(len(loaded.camera(cam)["recordingRules"]), 2)
            api.side_effect = None
            for row in loaded.camera(cam)["recordingRules"]:
                loaded.change_recording_rule({"cameraId": cam, "id": row["id"]}, delete=True)
            api.assert_called_with(path, update={"recording_schedule": {"time_ranges": []}})

    def test_motion_mode_persists_per_camera_and_updates_the_running_engine(self):
        tracks = {"main": {"available": True, "videoCodec": "hevc"}, "sub": {"available": False}}
        with patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            def add(name):
                return self.engine.save_camera({"name": name, "mainUrl": "rtsp://192.168.8.4/" + name})["camera"]["id"]
            selected, other = add("first"), add("second")
        settings = {"cameraId": selected, "recordingMode": "motion", "motionSensitivity": "high"}
        with patch.object(self.engine, "_alive", return_value=True), patch.object(self.engine, "api_json") as api:
            self.engine.set_recording_mode(settings)
            api.assert_called_once_with("/api/cameras/" + selected, update={"hub_motion_sensitivity": "high"})
        loaded = self._make_engine()
        cameras = {c["id"]: c for c in loaded._yaml(self.library)["cameras"]}
        self.assertEqual(cameras[selected]["hub_motion_sensitivity"], "high")
        self.assertEqual(cameras[other]["hub_motion_sensitivity"], "")
        self.assertEqual(loaded.camera(other)["motionSensitivity"], "medium")
        with patch.object(loaded, "_alive", return_value=True), patch.object(loaded, "api_json") as api:
            api.side_effect = SecurityBoundaryError("ENGINE_API_FAILED", "update failed", 502)
            with self.assertRaises(SecurityBoundaryError):
                loaded.set_recording_mode({**settings, "recordingMode": "continuous"})
            self.assertEqual(loaded.camera(selected)["recordingMode"], "motion")
            api.side_effect = None
            changed = loaded.set_recording_mode({**settings, "recordingMode": "continuous"})["camera"]
            api.assert_called_with("/api/cameras/" + selected, update={"hub_motion_sensitivity": ""})
            self.assertEqual(changed["motionSensitivity"], "high")

    def test_only_existing_dedicated_mounted_data_child_can_start(self):
        with self.assertRaisesRegex(SecurityBoundaryError, "专用录像目录"):
            self.engine.action("start")
        for path in ("/nas/pool0/u01/bak", "/nas/pool0/u02/data", "/nas/pool0/u01/data", "../outside", "/tmp"):
            with self.subTest(path=path), self.assertRaises(SecurityBoundaryError):
                self.engine.configure_storage(dict(self.storage, recordingDir=path))
        (self.library / "business.mp4").touch()
        with self.assertRaisesRegex(SecurityBoundaryError, "空目录"):
            self.engine.configure_storage(self.storage)
        (self.library / "business.mp4").unlink()
        self.engine.configure_storage(self.storage)
        self.sandbox.mount_checker = lambda _: False
        with patch.object(subprocess, "Popen") as launch, self.assertRaises(SecurityBoundaryError):
            self.engine.action("start")
        launch.assert_not_called()

    def test_symlink_cannot_be_selected(self):
        target = self.library.parent / "link"
        try:
            target.symlink_to(self.base, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaises(SecurityBoundaryError):
            self.engine.configure_storage(dict(self.storage, recordingDir="/nas/pool0/u01/data/link"))

    def test_switching_libraries_keeps_old_recordings_out_of_new_retention_index(self):
        self.engine.configure_storage(self.storage)
        first_db = self.engine.database_path
        first_db.write_bytes(b"previous index")
        second = self.library.parent / "second"
        second.mkdir()
        self.engine.configure_storage(dict(self.storage, recordingDir="/nas/pool0/u01/data/second"))
        self.assertNotEqual(first_db, self.engine.database_path)
        self.assertEqual(self.engine.database_path.name, Path(self.engine._yaml(second)["storage"]["db_path"]).name)
        self.engine.configure_storage(self.storage)
        self.assertEqual(b"previous index", self.engine.database_path.read_bytes())

    def test_explicit_probe_credentials_are_separate_from_argv_state_and_urls(self):
        tracks = {"streams": [
            {"codec_type": "video", "codec_name": "hevc", "width": 2560, "height": 1440, "avg_frame_rate": "25/1"},
            {"codec_type": "audio", "codec_name": "pcm_alaw", "channels": 1, "sample_rate": "8000"},
        ]}
        with patch.object(subprocess, "run", return_value=Mock(returncode=0, stdout=json.dumps(tracks).encode())) as run:
            camera = self.engine.save_camera({"name": "gate", "mainUrl": "rtsp://192.168.8.4:554/stream-secret?privatekey=x",
                                              "mainUsername": "owner", "mainPassword": "camera%pass",
                                              "subUrl": "rtsp://192.168.8.5/sub", "subUsername": "other",
                                              "subPassword": "sub-pass"})["camera"]
            self.assertEqual(2, run.call_count)
            argv, options = run.call_args_list[0]
            self.assertEqual("/usr/bin/ffprobe", argv[0][0])
            self.assertNotIn("camera%pass", str(argv))
            self.assertNotIn("192.168.8", str(argv))
            self.assertIn(b"owner:camera%25pass@192.168.8.4", options["input"])
            self.assertFalse(options["shell"])
            self.assertIs(options["stderr"], subprocess.DEVNULL)
        probe = camera["probed"]["main"]
        self.assertEqual(("hevc", 25, "pcm_alaw", 8000), (probe["videoCodec"], probe["fps"], probe["audioCodec"], probe["audioSampleRate"]))
        self.assertNotIn("privatekey", json.dumps(camera))
        self.assertNotIn("stream-secret", json.dumps(camera))
        self.engine.save_camera({"id": camera["id"], "name": "renamed", "keepMainPassword": True})
        cfg = self.engine._yaml(self.library)
        cam = cfg["cameras"][0]
        self.assertEqual("camera%pass", cam["password"])
        self.assertIn("other:sub-pass@", cam["sub_stream_url"])
        self.assertEqual("h265", cam["encoding"])
        for private in ("camera%pass", "sub-pass", "privatekey"):
            self.assertNotIn(private, self.engine.config_file.read_text(encoding="utf-8"))
            self.assertNotIn(private, json.dumps(self.engine.state()))
        recording = self.library / "original.mp4"
        recording.write_bytes(b"original")
        self.engine.delete_camera({"id": camera["id"], "confirmDelete": True})
        self.assertEqual(b"original", recording.read_bytes())
        self.assertNotIn("camera%pass", self.engine.secrets_file.read_text(encoding="utf-8"))

    def test_source_schemes_and_resolved_targets(self):
        for scheme, default_port in (("rtsp", 554), ("rtsps", 322)):
            saved = {"url": f"{scheme}://192.168.8.4/old", "username": "owner", "password": "secret"}
            for port, expected in ((default_port, "secret"), (8554, "")):
                updated = nvr_rtsp._stream_fields(
                    {"mainUrl": f"{scheme}://192.168.8.4:{port}/new", "keepMainPassword": True}, "main", saved)
                self.assertEqual(updated["password"], expected)
            self.assertEqual(nvr_rtsp._connect_url(saved, userinfo=False),
                             f"{scheme}://192.168.8.4:{default_port}/old")
        for url in ("http://192.168.0.2/", "rtsp://127.6.7.8/video", "rtsp://[::ffff:127.0.0.1]/",
                    "rtsp://[::1]/", "rtsp://0.0.0.0/", "rtsp://169.254.10.3/", "rtsp://host\noption x y"):
            with self.subTest(url=url), self.assertRaises(SecurityBoundaryError):
                self.engine.probe_camera({"mainUrl": url})
        with patch.object(nvr_rtsp.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.12", 554))]):
            with self.assertRaises(SecurityBoundaryError):
                self.engine.probe_camera({"mainUrl": "rtsp://cam.example/main"})

    def test_managed_process_private_config_groups_and_shutdown_grace(self):
        self.binary.with_name("mibee-nvr.capabilities.json").write_text(json.dumps({"humanArchive": 1}))
        self.engine = self._make_engine()
        self.engine.configure_storage(self.storage)
        child = Mock(pid=7654, stdout=io.BytesIO())
        child.poll.return_value = None
        with patch.object(nvr_engine, "resolve_data_owner_identity", return_value=(37666,37666,[37666,901,902])), \
                patch.object(os, "chown", create=True), patch.object(subprocess, "Popen", return_value=child) as launch:
            self.engine._start()
            argv, kw = launch.call_args
            cfg = json.loads(self.engine.yaml_file.read_text(encoding="utf-8"))
            self.assertEqual([str(self.binary), "-config", str(self.engine.yaml_file)], argv[0])
            self.assertEqual((37666,37666,[37666,901,902],0o007), (kw["user"],kw["group"],kw["extra_groups"],kw["umask"]))
            self.assertEqual("384MiB", kw["env"]["GOMEMLIMIT"])
            self.assertEqual("1", kw["env"]["NVR_ALLOW_EMPTY_UI"])
            self.assertEqual(self.library, Path(cfg["storage"]["root_dir"]))
            self.assertEqual("127.0.0.1:18125", cfg["server"]["listen"])
            for block in (cfg["ftp"], cfg["webdav"], cfg["server"]["rtsp"], cfg["server"]["discovery"]["mdns"],
                          cfg["server"]["discovery"]["udp"], cfg["time_sync"]["sntp"], cfg["update"]):
                self.assertIs(False, block["enabled"])
            self.assertFalse(cfg["update"]["auto_apply"])
            self.assertFalse(cfg["auth"]["local_bypass"])
            self.assertFalse(cfg["hls"]["low_latency"])
            self.assertNotIn(cfg["api_keys"][0]["key"], str(argv))
            self.engine.close()
            child.terminate.assert_called_once()
            child.wait.assert_called_once_with(timeout=20)

    def test_crashed_child_records_exit_code_and_backs_off(self):
        self.engine.process = Mock()
        self.engine.process.poll.return_value = -9
        self.assertFalse(self.engine._alive())
        self.assertIn("-9", self.engine.last_error)
        self.assertGreater(self.engine.next_attempt, time.monotonic())
        self.assertEqual(4, self.engine.retry_delay)
        self.assertIsNone(self.engine.alert_manager._notifier._thread)

        with patch("hub.notification_reporter._send_http_post", return_value=(False, None)):
            default_engine = nvr_engine.ManagedNvrEngine(self.base / "default-state", self.sandbox, self.binary)
            try:
                default_engine.process = Mock()
                default_engine.process.poll.return_value = -9
                self.assertFalse(default_engine._alive())
                reporter_thread = default_engine.alert_manager._notifier._thread
                self.assertIsNotNone(reporter_thread)
                self.assertTrue(reporter_thread.is_alive())
            finally:
                default_engine.close()
            self.assertFalse(reporter_thread.is_alive())

    def test_live_summary_persists_status_transitions_without_logging_every_poll(self):
        logger = log_utils.configure_service_logger("nvr", log_dir=self.base / "logs", root=self.base,
                                                    level="INFO", stream=io.StringIO(), dedup_window_sec=3600)
        self.addCleanup(log_utils._close_handlers, logger)
        self.engine.started = 100
        with patch.object(nvr_engine.time, "monotonic") as clock, \
                patch.object(nvr_engine.http.client, "HTTPConnection") as http:
            response = http.return_value.getresponse.return_value
            response.read.return_value = b"[]"
            for timestamp, pid, status in (
                    (100, 7, 503), (103, 7, 503),  # Ordinary startup grace.
                    (112, 7, 503), (115, 7, 503), (118, 7, 401),
                    (121, 7, 200), (124, 7, 200), (127, 7, 503),
                    (130, None, 200), (133, 8, 200)):  # New process isn't recovery of the old one.
                clock.return_value = timestamp
                response.status = status
                self.assertEqual(self.engine._live_summary(pid), ({}, pid is not None and status == 200))
        for handler in logger.handlers:
            handler.flush()
        lines = (self.base / "logs/nvr.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 4)
        self.assertIn("event=nvr_engine_summary_failed", lines[0])
        self.assertIn("http_status=503", lines[0])
        self.assertIn("event=nvr_engine_summary_failed", lines[1])
        self.assertIn("http_status=401", lines[1])
        self.assertIn("event=nvr_engine_summary_recovered", lines[2])
        self.assertIn("event=nvr_engine_summary_failed", lines[3])
        self.assertIn("http_status=503", lines[3])
        self.assertNotIn(self.engine.secrets["key"], "\n".join(lines))

    def test_owner_identity_looks_up_nas_login_and_its_groups(self):
        account = Mock(pw_name="u01", pw_uid=37666, pw_gid=37666)
        directory = Mock()
        directory.parent.name = "u01"
        directory.lstat.return_value = Mock(st_mode=0o41770, st_gid=37666, st_uid=100)
        with patch.object(security, "pwd", Mock()) as pwd, patch.object(os, "getgrouplist", create=True,
                                                                         return_value=[37666,901,902]) as groups:
            pwd.getpwnam.return_value = pwd.getpwuid.return_value = account
            self.assertEqual((37666,37666,[37666,901,902]), security.resolve_data_owner_identity(directory))
            pwd.getpwuid.assert_called_once_with(37666)
            groups.assert_called_once_with("u01",37666)

    def test_slow_state_http_does_not_block_recording_access_and_storage_is_cached(self):
        self.engine.configure_storage(self.storage)
        self.engine.process = Mock(pid=99999999)
        self.engine.process.poll.return_value = None
        entered, release, root_done = threading.Event(), threading.Event(), threading.Event()
        def slow(_):
            entered.set()
            release.wait(3)
            return []
        with patch.object(self.engine, "api_json", side_effect=slow):
            state_thread = threading.Thread(target=self.engine.state)
            state_thread.start()
            try:
                self.assertTrue(entered.wait(1))
                def lookup():
                    self.assertEqual(self.library, self.engine.recording_root())
                    root_done.set()
                lookup_thread = threading.Thread(target=lookup)
                lookup_thread.start()
                self.assertTrue(root_done.wait(1), "state held the configuration lock across HTTP")
                lookup_thread.join(1)
            finally:
                release.set()
                state_thread.join(3)
        self.engine.process = None
        self.engine._storage_cache = None
        with patch.object(nvr_engine.shutil, "disk_usage", wraps=nvr_engine.shutil.disk_usage) as usage:
            self.engine.state()
            self.engine.state()
            self.assertEqual(1, usage.call_count)

    def test_archive_channel_rename_history_and_timezone_survive_restart(self):
        tracks = {"streams": [{"codec_type":"video","codec_name":"h264","width":640,"height":480}]}
        with patch.object(subprocess,"run",return_value=Mock(returncode=0,stdout=json.dumps(tracks).encode())):
            first = self.engine.save_camera({"name":"门口/西侧", "mainUrl":"rtsp://192.168.8.4/main"})["camera"]
            self.assertEqual("01-门口_西侧",first["archiveDirectory"])
            self.engine.save_camera({"id":first["id"],"name":"前门"})
            self.assertEqual((first["id"],"01-门口_西侧","01-前门"),self.engine.recording_directories(first["id"]))
            self.engine.delete_camera({"id":first["id"],"confirmDelete":True})
            second=self.engine.save_camera({"name":"客厅","mainUrl":"rtsp://192.168.8.5/main"})["camera"]
            self.assertEqual(2,second["archiveChannel"])
        self.binary.with_name("mibee-nvr.capabilities.json").write_text(json.dumps({"humanArchive":1}))
        restarted = self._make_engine()
        self.assertEqual(self.engine.device_time_zone,restarted.device_time_zone)
        cfg=restarted._yaml(self.library)
        self.assertEqual("02-客厅",cfg["cameras"][0]["archive_directory"])
        self.assertEqual("30s",cfg["cameras"][0]["segment_duration"])
        restarted.configure_storage({**self.storage, "segmentSeconds": 300, "deviceTimeZone": "UTC"})
        loaded = self._make_engine()
        self.assertEqual(loaded.device_time_zone, "UTC")
        self.assertEqual(loaded._yaml(self.library)["cameras"][0]["segment_duration"], "300s")
        self.assertTrue(cfg["cameras"][0]["wall_clock_segments"])
        self.assertNotIn("archive_directory",self.engine._yaml(self.library)["cameras"][0])

    def test_legacy_shm_detection_ignores_symlinks_and_unrelated_files(self):
        self.engine.configure_storage(self.storage)
        self.engine.database_path.write_bytes(b"SQLite format 3\x00")
        db_stat = os.lstat(self.engine.database_path)
        expected_name = f"sqlite-shm-{db_stat.st_ino:x}-{db_stat.st_dev:x}"

        shm_dir = self.base / "shm"
        shm_dir.mkdir()
        matched = shm_dir / expected_name
        matched.write_bytes(b"\x00" * 32768)
        unrelated = shm_dir / "sqlite-shm-deadbeef-1234"
        unrelated.write_bytes(b"\x00" * 64)

        status = self.engine.legacy_shm_status(shm_dir=shm_dir)
        self.assertEqual(status, {"count": 1, "files": [{"name": expected_name, "sizeBytes": 32768}]})

        result = self.engine.clear_legacy_shm(shm_dir=shm_dir)
        self.assertEqual(result, {"cleared": 1, "legacyShm": {"count": 0, "files": []}})
        self.assertFalse(matched.exists())
        self.assertTrue(unrelated.exists())

        # Symlink with matching name must be ignored, not unlinked.
        matched.symlink_to(unrelated)
        self.assertEqual(self.engine.legacy_shm_status(shm_dir=shm_dir), {"count": 0, "files": []})
        self.assertEqual(self.engine.clear_legacy_shm(shm_dir=shm_dir), {"cleared": 0, "legacyShm": {"count": 0, "files": []}})
        self.assertTrue(matched.is_symlink())
        self.assertTrue(unrelated.exists())
