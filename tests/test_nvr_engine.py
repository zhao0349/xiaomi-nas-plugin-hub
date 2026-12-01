import json
import io
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from hub import security
from hub.security import DataPoolSandbox, SecurityBoundaryError
from hub.services import nvr_engine


class NvrEngineTest(unittest.TestCase):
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
        self.engine = nvr_engine.ManagedNvrEngine(self.base / "state", self.sandbox, self.binary)
        self.storage = {"recordingDir": "/nas/pool0/u01/data/clips", "diskThresholdPercent": 85, "retentionDays": 30}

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
                updated = nvr_engine._stream_fields(
                    {"mainUrl": f"{scheme}://192.168.8.4:{port}/new", "keepMainPassword": True}, "main", saved)
                self.assertEqual(updated["password"], expected)
            self.assertEqual(nvr_engine._connect_url(saved, userinfo=False),
                             f"{scheme}://192.168.8.4:{default_port}/old")
        for url in ("http://192.168.0.2/", "rtsp://127.6.7.8/video", "rtsp://[::ffff:127.0.0.1]/",
                    "rtsp://[::1]/", "rtsp://0.0.0.0/", "rtsp://169.254.10.3/", "rtsp://host\noption x y"):
            with self.subTest(url=url), self.assertRaises(SecurityBoundaryError):
                self.engine.probe_camera({"mainUrl": url})
        with patch.object(nvr_engine.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.12", 554))]):
            with self.assertRaises(SecurityBoundaryError):
                self.engine.probe_camera({"mainUrl": "rtsp://cam.example/main"})

    def test_managed_process_private_config_groups_and_shutdown_grace(self):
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
