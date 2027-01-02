"""First-party WebDAV HTTPS share, remote publishing, and cloud helper tests."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import ssl
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from hub.security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    atomic_write_private_json as real_atomic_write_json,
)
from adapters.webdav.runtime.xmhub_webdav import WebdavBackend


class WebdavShareRemoteTest(unittest.TestCase):
    def test_invalid_rotated_token_is_rejected_before_save(self):
        from adapters.webdav.runtime.xmhub_webdav.webdav_cloud import refreshed_account
        with self.assertRaises(SecurityBoundaryError):
            refreshed_account("[remote]\ntoken = invalid-token")
        self.assertEqual(refreshed_account('[remote]\ntoken = {"access_token":"a","refresh_token":"b"}'),
                         {"token":'{"access_token":"a","refresh_token":"b"}'})

    def test_non_object_share_config_does_not_abort_webdav(self):
        from adapters.webdav.runtime.xmhub_webdav.webdav_share import WebdavShare
        from hub.security import DataPoolSandbox
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            sandbox = DataPoolSandbox(work/"pool", "u10001")
            sandbox.data_root.mkdir(parents=True)
            (work/"webdav-share.json").write_text("[]")
            share = WebdavShare(work,sandbox,"/unused")
            self.assertFalse(share.status()["enabled"])
            self.assertTrue(share.status()["error"])

    def test_remote_publish_start_failure_releases_retry_state(self):
        from adapters.webdav.runtime.xmhub_webdav.webdav_remote import WebdavRemote
        with tempfile.TemporaryDirectory() as tmp:
            remote = WebdavRemote(Path(tmp),"/unused",lambda:{"running":True,"port":5006})
            remote._cfg["mode"]="ddns"
            with mock.patch("adapters.webdav.runtime.xmhub_webdav.webdav_remote.threading.Thread.start",side_effect=RuntimeError("unavailable")):
                remote.tick()
            self.assertFalse(remote._publishing)
            self.assertEqual(remote._status,"error")
            self.assertGreater(remote._retry_at,time.monotonic())

    def test_running_share_checks_leaf_renewal_when_host_changes(self):
        from adapters.webdav.runtime.xmhub_webdav.webdav_share import WebdavShare
        with tempfile.TemporaryDirectory() as tmp:
            share=WebdavShare(Path(tmp),DataPoolSandbox(Path(tmp)/"pool","u10001"),"/unused")
            share._config.update(enabled=True,certificateMode="selfSigned",
                                 localTLS={"host":"192.0.2.10","renewAfter":time.time()+3600})
            share._proc=mock.Mock()
            share._proc.poll.return_value=None
            with mock.patch("adapters.webdav.runtime.xmhub_webdav.webdav_share._lan_host",return_value="192.0.2.11"), mock.patch.object(share,"restore") as renew:
                share.tick()
                renew.assert_called_once()

    def test_running_share_rolls_back_when_new_port_fails(self):
        from adapters.webdav.runtime.xmhub_webdav.webdav_share import WebdavShare
        with tempfile.TemporaryDirectory() as tmp:
            work=Path(tmp)
            sandbox=DataPoolSandbox(work/"pool","u10001")
            sandbox.data_root.mkdir(parents=True)
            share=WebdavShare(work,sandbox,"/unused")
            share._config.update(enabled=True,directory="/data/share",username="fixture",password="fixture")
            previous=share._config.copy()
            share._proc=mock.Mock()
            share._proc.poll.return_value=None
            def launch(cfg,*a):
                if cfg["port"]==6000:
                    raise SecurityBoundaryError("WEBDAV_SHARE_START_FAILED","synthetic bind failure",409)
                share._proc=mock.Mock()
                share._proc.poll.return_value=None
            with mock.patch.object(share,"_directory",return_value=sandbox.data_root), mock.patch.object(share,"_prepare_tls",return_value=("cert","key")), mock.patch.object(share,"_launch",side_effect=launch):
                status=share._apply({**previous,"port":6000})
            self.assertTrue(status["running"])
            self.assertEqual(status["port"],previous["port"])
            self.assertIn("恢复原共享",status["error"])

    def test_share_rollback_keeps_old_config_when_old_directory_or_tls_is_unavailable(self):
        from adapters.webdav.runtime.xmhub_webdav.webdav_share import WebdavShare
        for failed_stage in ("directory", "tls"):
            with self.subTest(failed_stage=failed_stage), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                sandbox = DataPoolSandbox(work / "pool", "u10001")
                sandbox.data_root.mkdir(parents=True)
                share = WebdavShare(work, sandbox, "/unused")
                share._config.update(enabled=True, directory="/data/share", username="fixture", password="fixture")
                previous = share._config.copy()
                real_atomic_write_json(share.path, previous)
                share._proc = mock.Mock()
                share._proc.poll.return_value = None
                def directory(cfg):
                    if failed_stage == "directory" and cfg["port"] == previous["port"]:
                        raise OSError(errno.ENOENT, "synthetic old directory unavailable")
                    return sandbox.data_root
                def tls(cfg):
                    if failed_stage == "tls" and cfg["port"] == previous["port"]:
                        raise OSError(errno.EIO, "synthetic old TLS unavailable")
                    return "cert", "key"
                with mock.patch.object(share, "_directory", side_effect=directory), \
                     mock.patch.object(share, "_prepare_tls", side_effect=tls), \
                     mock.patch.object(share, "_launch", side_effect=OSError("synthetic new listener failure")):
                    status = share.configure({"port": 6000})
                self.assertFalse(status["running"])
                self.assertTrue(status["enabled"])
                self.assertEqual(share._config, previous)
                self.assertEqual(json.loads(share.path.read_text()), previous)
                self.assertEqual(WebdavShare(work, sandbox, "/unused")._config, previous)
                self.assertIn("待启动", status["error"])


    def test_share_start_reports_exit_or_readiness_timeout_without_process_output(self) -> None:
        from adapters.webdav.runtime.xmhub_webdav import webdav_share as ws

        for rc, reason in ((7, "child_exit"), (None, "probe_timeout")):
            with self.subTest(rc=rc), tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
                sandbox = mock.Mock(default_logical_root="/data", data_root=Path(tmp))
                sandbox.require_existing_host_dir.return_value = ("/data/share", Path(tmp))
                share = ws.WebdavShare(Path(tmp), sandbox, "rclone")
                stack.enter_context(mock.patch.object(share, "_prepare_tls", return_value=("cert", "key")))
                if os.name == "posix":
                    stack.enter_context(mock.patch.object(ws, "resolve_data_owner_identity",
                                                          return_value=(os.getuid(), os.getgid(), [])))
                sock = stack.enter_context(mock.patch.object(ws.socket, "socket"))
                sock.return_value.__enter__.return_value.connect_ex.return_value = 1
                proc = stack.enter_context(mock.patch.object(ws.subprocess, "Popen")).return_value
                proc.poll.return_value = rc
                stack.enter_context(mock.patch.object(ws.time, "monotonic", side_effect=[0, 0, 8]))
                log = stack.enter_context(mock.patch.object(ws, "_log"))
                status = share.configure({"enabled": True, "directory": "/data/share",
                                          "username": "test", "password": "secret-fixture"})
                self.assertFalse(status["running"])
                self.assertIn("HTTPS 共享启动失败", status["error"])
                log.assert_called_once()
                self.assertEqual((log.call_args.kwargs["reason"], log.call_args.kwargs["rc"]), (reason, rc))
                self.assertNotIn("secret-fixture", repr(log.call_args))
                self.assertEqual(proc.terminate.call_count, int(rc is None))

    def test_webdav_remote_verify_share_certificate_enforces_tls_v1_2(self) -> None:
        from adapters.webdav.runtime.xmhub_webdav.webdav_remote import _verify_share_certificate

        fake_ctx = mock.MagicMock()
        fake_ctx.verify_flags = 0
        with (
            mock.patch("adapters.webdav.runtime.xmhub_webdav.webdav_remote.ssl.create_default_context", return_value=fake_ctx),
            mock.patch("adapters.webdav.runtime.xmhub_webdav.webdav_remote.socket.create_connection") as create_conn,
        ):
            sock_obj = mock.MagicMock()
            create_conn.return_value.__enter__.return_value = sock_obj
            _verify_share_certificate({"certificatePem": "PEM", "port": 5006}, "dav.example.com")
        self.assertEqual(fake_ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
        fake_ctx.wrap_socket.assert_called_once_with(sock_obj, server_hostname="dav.example.com")

    def test_webdav_legacy_settings_state_file_ignored_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            state_dir = work / "state"
            pool_mount = work / "pool"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir.mkdir(parents=True)
            (state_dir / "webdav-state.json").write_text(
                json.dumps(
                    {
                        "httpsEnabled": False,
                        "httpsPort": 5006,
                        "readOnlyGuest": True,
                        "connections": [],
                        "tasks": [],
                    }
                ),
                encoding="utf-8",
            )
            wd = WebdavBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            try:
                status = wd.get_status()
                self.assertTrue(status["ok"])
                self.assertNotIn("settings", status)
            finally:
                wd.close()


if __name__ == "__main__":
    unittest.main()
